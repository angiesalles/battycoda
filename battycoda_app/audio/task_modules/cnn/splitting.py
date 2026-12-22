"""Sample collection and leakage-safe train/test splitting for 1D-CNN training."""

import logging
import math
import os
import random
from collections import Counter, defaultdict
from dataclasses import dataclass

from .preprocessing import WaveformSampleRef

logger = logging.getLogger(__name__)


@dataclass
class SplitResult:
    """Result of splitting labeled waveform references into train and test partitions."""

    train_samples: list[WaveformSampleRef]
    test_samples: list[WaveformSampleRef]
    requested_mode: str
    effective_mode: str
    fallback_reason: str | None
    train_group_count: int
    test_group_count: int


def _recording_group_key(recording) -> str:
    """Key shared by all clips of one original recording, so they stay on one side of the split."""
    if recording.source_recording:
        return f"source_{recording.source_recording}"
    return f"recording_{recording.id}"


def _resolve_task_wav_and_group(task) -> tuple[str | None, str]:
    """Return (wav_path, recording_group_key) for a labeled Task."""
    batch = task.batch
    wav_path = None
    if batch and batch.wav_file:
        try:
            wav_path = batch.wav_file.path
        except Exception:
            wav_path = None

    if not wav_path and task.source_segment_id and task.source_segment and task.source_segment.recording:
        rec = task.source_segment.recording
        if rec.wav_file:
            try:
                wav_path = rec.wav_file.path
            except Exception:
                wav_path = None

    if not wav_path or not os.path.exists(wav_path):
        return None, ""

    if task.source_segment_id and task.source_segment and task.source_segment.recording_id:
        group_key = _recording_group_key(task.source_segment.recording)
    elif (
        batch
        and batch.classification_run_id
        and batch.classification_run
        and batch.classification_run.segmentation_id
        and batch.classification_run.segmentation.recording_id
    ):
        group_key = _recording_group_key(batch.classification_run.segmentation.recording)
    else:
        group_key = f"wav_{os.path.abspath(wav_path)}"

    return wav_path, group_key


def collect_samples_from_batch(task_batch) -> list[WaveformSampleRef]:
    """Collect labeled WaveformSampleRef entries from a single TaskBatch."""
    from battycoda_app.models.task import Task

    tasks = (
        Task.objects.filter(batch=task_batch, is_done=True, label__isnull=False)
        .exclude(label="")
        .select_related(
            "batch",
            "batch__classification_run__segmentation__recording",
            "source_segment__recording",
        )
    )

    samples: list[WaveformSampleRef] = []
    for task in tasks:
        wav_path, group_key = _resolve_task_wav_and_group(task)
        if not wav_path:
            continue
        samples.append(
            WaveformSampleRef(
                wav_path=wav_path,
                onset=float(task.onset),
                offset=float(task.offset),
                label=task.label.strip(),
                group_key=group_key,
                batch_id=task.batch_id,
                project_id=task.project_id,
                task_id=task.id,
            )
        )
    return samples


def get_imported_labels(scheme, group=None, user=None):
    """Imported labels of a scheme that nobody has replaced with a human annotation.

    A finished annotation task turns the segment's label into a "human_task" one, so
    these never overlap with the labeled tasks.
    """
    from battycoda_app.models.classification import SegmentLabel

    qs = SegmentLabel.objects.filter(scheme=scheme, provenance="imported", segment__recording__hidden=False)
    if group is not None:
        return qs.filter(segment__recording__group=group)
    if user is not None:
        return qs.filter(segment__recording__created_by=user)
    return qs


def _sample_from_imported_label(imported) -> WaveformSampleRef | None:
    segment = imported.segment
    recording = segment.recording
    if not recording.wav_file or not os.path.exists(recording.wav_file.path):
        return None
    return WaveformSampleRef(
        wav_path=recording.wav_file.path,
        onset=float(segment.onset),
        offset=float(segment.offset),
        label=imported.label_text,
        group_key=_recording_group_key(recording),
        project_id=recording.project_id,
    )


def collect_samples_for_species(
    species,
    group=None,
    user=None,
    batch_ids: list[int] | None = None,
    project_ids: list[int] | None = None,
    max_samples: int = 5000,
    seed: int = 42,
) -> tuple[list[WaveformSampleRef], int]:
    """Collect labeled WaveformSampleRef entries across a species, optionally filtered by batch/project.

    Uses finished annotation tasks and labels imported with the segments. Imported
    labels belong to no task batch, so a batch filter leaves them out.
    """
    from battycoda_app.models.task import Task

    qs = Task.objects.filter(species=species, is_done=True, label__isnull=False).exclude(label="")
    if group is not None:
        qs = qs.filter(group=group)
    elif user is not None:
        qs = qs.filter(created_by=user)

    if batch_ids:
        qs = qs.filter(batch_id__in=[int(b) for b in batch_ids])
    if project_ids:
        qs = qs.filter(project_id__in=[int(p) for p in project_ids])

    imported_qs = get_imported_labels(species, group=group, user=user)
    if batch_ids:
        imported_qs = imported_qs.none()
    if project_ids:
        imported_qs = imported_qs.filter(segment__recording__project_id__in=[int(p) for p in project_ids])

    by_label: dict[str, list[tuple[str, int]]] = defaultdict(list)
    for task_id, label in qs.order_by("id").values_list("id", "label"):
        by_label[label.strip()].append(("task", task_id))
    for imported_id, label in imported_qs.order_by("id").values_list("id", "label_text"):
        by_label[label].append(("imported", imported_id))

    total_available = sum(len(entries) for entries in by_label.values())
    if total_available == 0:
        return [], 0

    if max_samples and total_available > max_samples:
        rng = random.Random(seed)
        selected: list[tuple[str, int]] = []
        for _label, entries in sorted(by_label.items()):
            alloc = max(2, round(len(entries) / total_available * max_samples))
            selected.extend(rng.sample(entries, min(alloc, len(entries))))
        if len(selected) > max_samples:
            selected = rng.sample(selected, max_samples)
        qs = qs.filter(id__in=[entry_id for kind, entry_id in selected if kind == "task"])
        imported_qs = imported_qs.filter(id__in=[entry_id for kind, entry_id in selected if kind == "imported"])

    qs = qs.select_related(
        "batch",
        "batch__classification_run__segmentation__recording",
        "source_segment__recording",
    )

    samples: list[WaveformSampleRef] = []
    for task in qs:
        wav_path, group_key = _resolve_task_wav_and_group(task)
        if not wav_path:
            continue
        samples.append(
            WaveformSampleRef(
                wav_path=wav_path,
                onset=float(task.onset),
                offset=float(task.offset),
                label=task.label.strip(),
                group_key=group_key,
                batch_id=task.batch_id,
                project_id=task.project_id,
                task_id=task.id,
            )
        )
    for imported in imported_qs.order_by("id").select_related("segment__recording"):
        sample = _sample_from_imported_label(imported)
        if sample:
            samples.append(sample)
    return samples, total_available


def collect_samples_from_folder(folder_path: str) -> list[WaveformSampleRef]:
    """Collect labeled full-file WAV references from a training_data folder (NUMBER_LABEL.wav)."""
    from battycoda_app.views_classification.folder_training import _parse_label_from_filename

    if not os.path.isdir(folder_path):
        raise ValueError(f"Training folder does not exist: {folder_path}")

    samples: list[WaveformSampleRef] = []
    for fname in sorted(os.listdir(folder_path)):
        if not fname.lower().endswith(".wav"):
            continue
        label = _parse_label_from_filename(fname)
        if not label:
            continue
        full_path = os.path.join(folder_path, fname)
        samples.append(
            WaveformSampleRef(
                wav_path=full_path,
                onset=0.0,
                offset=None,
                label=label.strip(),
                group_key=f"file_{fname}",
            )
        )
    return samples


def _stratified_random_split(
    samples: list[WaveformSampleRef],
    test_fraction: float = 0.2,
    seed: int = 42,
) -> tuple[list[WaveformSampleRef], list[WaveformSampleRef]]:
    """Perform a call-level stratified 80/20 split matching Raven's Rousettus script."""
    rng = random.Random(seed)
    by_label: dict[str, list[WaveformSampleRef]] = defaultdict(list)
    for sample in samples:
        by_label[sample.label].append(sample)

    train_samples: list[WaveformSampleRef] = []
    test_samples: list[WaveformSampleRef] = []

    for label in sorted(by_label.keys()):
        items = list(by_label[label])
        rng.shuffle(items)
        if len(items) <= 1:
            train_samples.extend(items)
            continue
        n_train = max(1, int(math.floor((1.0 - test_fraction) * len(items))))
        if n_train >= len(items):
            n_train = len(items) - 1
        train_samples.extend(items[:n_train])
        test_samples.extend(items[n_train:])

    rng.shuffle(train_samples)
    rng.shuffle(test_samples)
    return train_samples, test_samples


def _draw_test_groups(
    group_keys: list[str],
    group_counts: dict[str, Counter],
    total_counts: Counter,
    target_size: int,
    rng: random.Random,
) -> list[str]:
    """Pick recordings in random order until the test set is big enough.

    Skips a recording if it would overshoot the target or leave a call type without training calls.
    """
    order = list(group_keys)
    rng.shuffle(order)
    remaining = Counter(total_counts)

    def keeps_all_classes_in_training(group):
        return all(remaining[label] - count >= 1 for label, count in group_counts[group].items())

    chosen: list[str] = []
    size = 0
    for group in order:
        if size >= target_size or len(chosen) >= len(group_keys) - 1:
            break
        group_size = group_counts[group].total()
        if size + group_size > math.ceil(1.1 * target_size) or not keeps_all_classes_in_training(group):
            continue
        chosen.append(group)
        remaining.subtract(group_counts[group])
        size += group_size

    if not chosen:
        # Only large recordings: hold out the one closest to the target size.
        allowed = [group for group in order if keeps_all_classes_in_training(group)]
        if allowed:
            chosen = [min(allowed, key=lambda group: abs(group_counts[group].total() - target_size))]
    return chosen


def _recording_grouped_split(
    samples: list[WaveformSampleRef],
    test_fraction: float = 0.2,
    seed: int = 42,
    draws: int = 200,
) -> tuple[list[WaveformSampleRef], list[WaveformSampleRef], str | None]:
    """Assign entire recordings to train vs. test so no recording spans both partitions.

    Draws random sets of recordings and keeps the one in which every call type is
    closest to `test_fraction`, so that rare call types can be evaluated too.

    Returns (train_samples, test_samples, fallback_reason_or_none).
    Falls back to stratified_random if a split by recording is impossible or meaningless.
    """
    by_group: dict[str, list[WaveformSampleRef]] = defaultdict(list)
    for sample in samples:
        by_group[sample.group_key].append(sample)

    fallback_reason = None
    if len(by_group) < 2:
        fallback_reason = (
            "All labeled calls originate from a single recording; used stratified 80/20 call split instead."
        )
    elif len(by_group) == len(samples):
        fallback_reason = (
            "Every call is a separate file and the original recordings are unknown, so calls from one recording "
            "can be in both training and test set; used stratified 80/20 call split instead."
        )
    if fallback_reason:
        train_s, test_s = _stratified_random_split(samples, test_fraction=test_fraction, seed=seed)
        return train_s, test_s, fallback_reason

    total_counts = Counter(s.label for s in samples)
    group_counts = {group: Counter(s.label for s in items) for group, items in by_group.items()}
    target_size = max(1, round(len(samples) * test_fraction))
    rng = random.Random(seed)
    group_keys = sorted(by_group)

    best_groups: list[str] = []
    best_imbalance = math.inf
    for _ in range(draws):
        groups = _draw_test_groups(group_keys, group_counts, total_counts, target_size, rng)
        if not groups:
            continue
        test_counts = sum((group_counts[group] for group in groups), Counter())
        imbalance = sum(abs(test_counts[label] / total - test_fraction) for label, total in total_counts.items())
        if imbalance < best_imbalance:
            best_groups, best_imbalance = groups, imbalance

    if not best_groups:
        train_s, test_s = _stratified_random_split(samples, test_fraction=test_fraction, seed=seed)
        return (
            train_s,
            test_s,
            "Each recording uniquely contained an entire call type; used stratified 80/20 call split so all call types remain in training.",
        )

    test_group_set = set(best_groups)
    train_samples = [s for group in group_keys if group not in test_group_set for s in by_group[group]]
    test_samples = [s for group in sorted(test_group_set) for s in by_group[group]]

    rng.shuffle(train_samples)
    rng.shuffle(test_samples)
    return train_samples, test_samples, None


def split_samples(
    samples: list[WaveformSampleRef],
    split_mode: str = "recording_grouped",
    test_fraction: float = 0.2,
    explicit_test_samples: list[WaveformSampleRef] | None = None,
    seed: int = 42,
) -> SplitResult:
    """Split samples according to `recording_grouped`, `explicit_split`, or `stratified_random`."""
    mode = (split_mode or "recording_grouped").strip().lower()

    if mode == "explicit_split":
        if not samples or not explicit_test_samples:
            raise ValueError("Explicit split requires non-empty training and testing selections.")
        train_labels = {s.label for s in samples}
        if len(train_labels) < 2:
            raise ValueError("Training partition in explicit split must contain at least 2 distinct call types.")
        return SplitResult(
            train_samples=list(samples),
            test_samples=list(explicit_test_samples),
            requested_mode="explicit_split",
            effective_mode="explicit_split",
            fallback_reason=None,
            train_group_count=len({s.group_key for s in samples}),
            test_group_count=len({s.group_key for s in explicit_test_samples}),
        )

    all_labels = {s.label for s in samples}
    if len(all_labels) < 2:
        raise ValueError(f"At least 2 distinct call types are required for CNN training (found {len(all_labels)}).")
    if len(samples) < 5:
        raise ValueError(f"At least 5 labeled calls are required for CNN training (found {len(samples)}).")

    if mode == "stratified_random":
        train_s, test_s = _stratified_random_split(samples, test_fraction=test_fraction, seed=seed)
        return SplitResult(
            train_samples=train_s,
            test_samples=test_s,
            requested_mode="stratified_random",
            effective_mode="stratified_random",
            fallback_reason=None,
            train_group_count=len({s.group_key for s in train_s}),
            test_group_count=len({s.group_key for s in test_s}),
        )

    # Default: recording_grouped
    train_s, test_s, fallback_reason = _recording_grouped_split(samples, test_fraction=test_fraction, seed=seed)
    effective_mode = "stratified_random" if fallback_reason else "recording_grouped"
    return SplitResult(
        train_samples=train_s,
        test_samples=test_s,
        requested_mode="recording_grouped",
        effective_mode=effective_mode,
        fallback_reason=fallback_reason,
        train_group_count=len({s.group_key for s in train_s}),
        test_group_count=len({s.group_key for s in test_s}),
    )
