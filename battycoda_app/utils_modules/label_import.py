"""Attach call labels and the original recording name that arrive together with imported segments."""

from dataclasses import dataclass, field

from ..models.classification import SegmentLabel
from ..models.organization import Call
from ..models.recording import Recording


@dataclass
class LabelImportResult:
    """What happened to the labels of one or more imported pickle files."""

    imported: int = 0
    # Labels that could not be stored because the recording has no label scheme.
    skipped_no_scheme: int = 0
    # Labels stored as text only, because the scheme has no such label.
    unknown: set[str] = field(default_factory=set)

    def add(self, other):
        self.imported += other.imported
        self.skipped_no_scheme += other.skipped_no_scheme
        self.unknown |= other.unknown

    @property
    def warning(self):
        """Plain-text explanation of anything the user should fix, or an empty string."""
        parts = []
        if self.skipped_no_scheme:
            parts.append(
                f"{self.skipped_no_scheme} labels were not imported because the recording has no label scheme. "
                f"Choose a label scheme / species for the recording and import the pickle file again."
            )
        if self.unknown:
            names = sorted(self.unknown)
            shown = ", ".join(names[:10]) + (", ..." if len(names) > 10 else "")
            parts.append(f"These labels are not in the label scheme and were saved as text only: {shown}.")
        return " ".join(parts)


def save_source_recording(recording, source_recording):
    """Remember which original recording a clip was cut from, if the pickle file says so."""
    if source_recording:
        # update() skips the post_save signals, which would process the audio again
        Recording.all_objects.filter(pk=recording.pk).update(source_recording=source_recording)
        recording.source_recording = source_recording


def save_imported_labels(segments, labels, scheme, user):
    """Write labels for freshly created segments into the given label scheme.

    Args:
        segments: Saved Segment objects, in the order of the pickle file
        labels: One string per segment ("" for unlabeled), or None if the file has no labels
        scheme: The recording's label scheme (Species), or None
        user: The importing user

    Returns:
        LabelImportResult
    """
    if labels is None:
        return LabelImportResult()

    labeled = [(segment, label) for segment, label in zip(segments, labels, strict=True) if label]
    if not labeled:
        return LabelImportResult()
    if scheme is None:
        return LabelImportResult(skipped_no_scheme=len(labeled))

    label_ids = dict(Call.objects.filter(species=scheme).values_list("short_name", "id"))
    SegmentLabel.objects.bulk_create(
        [
            SegmentLabel(
                segment=segment,
                scheme=scheme,
                label_id=label_ids.get(label),
                label_text=label,
                provenance="imported",
                updated_by=user,
            )
            for segment, label in labeled
        ],
        batch_size=1000,
    )
    return LabelImportResult(imported=len(labeled), unknown={label for _, label in labeled if label not in label_ids})
