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
        group_key = f"recording_{task.source_segment.recording_id}"
    elif (
        batch
        and batch.classification_run_id
        and batch.classification_run
        and batch.classification_run.segmentation_id
        and batch.classification_run.segmentation.recording_id
    ):
        group_key = f"recording_{batch.classification_run.segmentation.recording_id}"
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
            "batch__classification_run__segmentation",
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


def collect_samples_for_species(
    species,
    group=None,
    user=None,
    batch_ids: list[int] | None = None,
    project_ids: list[int] | None = None,
    max_samples: int = 5000,
    seed: int = 42,
) -> tuple[list[WaveformSampleRef], int]:
    """Collect labeled WaveformSampleRef entries across a species, optionally filtered by batch/project."""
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

    total_available = qs.count()
    if total_available == 0:
        return [], 0

    if max_samples and total_available > max_samples:
        rng = random.Random(seed)
        by_label: dict[str, list[int]] = defaultdict(list)
        for task_id, label in qs.values_list("id", "label"):
            by_label[label].append(task_id)

        sampled_ids: list[int] = []
        for _label, ids in sorted(by_label.items()):
            alloc = max(2, round(len(ids) / total_available * max_samples))
            alloc = min(alloc, len(ids))
            sampled_ids.extend(rng.sample(ids, alloc))

        if len(sampled_ids) > max_samples:
            sampled_ids = rng.sample(sampled_ids, max_samples)

        qs = qs.filter(id__in=sampled_ids)

    qs = qs.select_related(
        "batch",
        "batch__classification_run__segmentation",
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


def _recording_grouped_split(
    samples: list[WaveformSampleRef],
    test_fraction: float = 0.2,
    seed: int = 42,
) -> tuple[list[WaveformSampleRef], list[WaveformSampleRef], str | None]:
    """Assign entire recordings to train vs. test so no WAV spans both partitions.

    Returns (train_samples, test_samples, fallback_reason_or_none).
    Falls back to stratified_random if fewer than 2 recordings exist or if no
    non-empty recording holdout preserves every class in the training partition.
    """
    by_group: dict[str, list[WaveformSampleRef]] = defaultdict(list)
    for sample in samples:
        by_group[sample.group_key].append(sample)

    if len(by_group) < 2:
        train_s, test_s = _stratified_random_split(samples, test_fraction=test_fraction, seed=seed)
        return (
            train_s,
            test_s,
            "All labeled calls originate from a single recording; used stratified 80/20 call split instead.",
        )

    total_counts = Counter(s.label for s in samples)
    group_counts: dict[str, Counter] = {g: Counter(s.label for s in items) for g, items in by_group.items()}

    rng = random.Random(seed)
    group_keys = sorted(by_group.keys())
    rng.shuffle(group_keys)

    target_test_size = max(1, int(round(len(samples) * test_fraction)))
    remaining_train_counts = Counter(total_counts)
    selected_test_groups: list[str] = []
    covered_test_classes: set[str] = set()
    current_test_size = 0

    # Greedily pick candidate test groups that keep >=1 training sample for every class
    candidates = list(group_keys)
    while candidates and current_test_size < target_test_size:
        # Keep at least 1 group in train
        if len(selected_test_groups) >= len(group_keys) - 1:
            break

        best_group = None
        best_score = None

        for g in candidates:
            gc = group_counts[g]
            # Never starve any class completely from the training set
            if any(remaining_train_counts[lbl] - gc[lbl] < 1 for lbl in gc):
                continue

            g_size = len(by_group[g])
            # Avoid hugely overshooting test_fraction when already non-empty
            if current_test_size > 0 and (current_test_size + g_size) > int(math.ceil(len(samples) * 0.45)):
                continue

            new_classes = len(set(gc.keys()) - covered_test_classes)
            dist_after = abs(target_test_size - (current_test_size + g_size))
            # Higher new_classes is better; smaller distance to target_test_size is better
            score = (new_classes, -dist_after)
            if best_score is None or score > best_score:
                best_score = score
                best_group = g

        if best_group is None:
            break

        selected_test_groups.append(best_group)
        candidates.remove(best_group)
        remaining_train_counts.subtract(group_counts[best_group])
        covered_test_classes.update(group_counts[best_group].keys())
        current_test_size += len(by_group[best_group])

    if not selected_test_groups:
        train_s, test_s = _stratified_random_split(samples, test_fraction=test_fraction, seed=seed)
        return (
            train_s,
            test_s,
            "Each recording uniquely contained an entire call type; used stratified 80/20 call split so all call types remain in training.",
        )

    test_group_set = set(selected_test_groups)
    train_samples = [s for g, items in by_group.items() if g not in test_group_set for s in items]
    test_samples = [s for g in selected_test_groups for s in by_group[g]]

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
