"""
Utility functions for exporting task and multi-axis segment label data.
"""

import csv
from io import StringIO


def _csv_line(row: list) -> str:
    """Serialize a single CSV row to string using Python's csv module."""
    buf = StringIO()
    csv.writer(buf).writerow(row)
    return buf.getvalue()


def generate_tasks_csv(tasks):
    """
    Generate CSV content for a list of tasks.
    Preserves legacy columns 1-17 in order and appends Axis & Dimension metadata.
    """
    output = StringIO()
    writer = csv.writer(output)

    writer.writerow(
        [
            "Task ID",
            "Onset (s)",
            "Offset (s)",
            "Duration (s)",
            "Status",
            "Label",
            "Classification Result",
            "Confidence",
            "Notes",
            "WAV File",
            "Species",
            "Project",
            "Created By",
            "Annotated By",
            "Created At",
            "Updated At",
            "Annotated At",
            "Axis",
            "Dimension",
        ]
    )

    for task in tasks:
        writer.writerow(
            [
                task.id,
                task.onset,
                task.offset,
                task.offset - task.onset,
                task.status,
                "" if task.status == "pending" else task.label if task.label else "",
                task.classification_result if task.classification_result else "",
                task.confidence if task.confidence is not None else "",
                task.notes.replace("\n", " ").replace("\r", "") if task.notes else "",
                task.wav_file_name,
                task.species.name if task.species else "",
                task.project.name if task.project else "",
                task.created_by.username,
                task.annotated_by.username if task.annotated_by else "",
                task.created_at.strftime("%Y-%m-%d %H:%M:%S"),
                task.updated_at.strftime("%Y-%m-%d %H:%M:%S"),
                task.annotated_at.strftime("%Y-%m-%d %H:%M:%S") if task.annotated_at else "",
                task.species.effective_axis_label if task.species else "",
                task.species.dimension if task.species else "",
            ]
        )

    return output.getvalue()


def generate_wide_segments_csv_rows(recordings_qs):
    """
    Stream a wide multi-axis CSV with one row per Segment across recordings_qs.
    Each LabelScheme present in SegmentLabel gets three columns: [Label], [Confidence], [Provenance].
    """
    from ..models.classification import SegmentLabel
    from ..models.organization import Species
    from ..models.segmentation import Segment

    recording_ids = list(recordings_qs.values_list("id", flat=True))
    schemes = list(
        Species.objects.filter(segment_labels__segment__recording_id__in=recording_ids)
        .distinct()
        .order_by("dimension", "name", "id")
    )

    header = [
        "Segment ID",
        "Recording ID",
        "Recording Name",
        "WAV File",
        "Project",
        "Default Subject",
        "Onset (s)",
        "Offset (s)",
        "Duration (s)",
    ]
    for scheme in schemes:
        col_prefix = f"{scheme.name} ({scheme.effective_axis_label})"
        header.extend(
            [
                f"{col_prefix} [Label]",
                f"{col_prefix} [Confidence]",
                f"{col_prefix} [Provenance]",
            ]
        )
    yield _csv_line(header)

    if not recording_ids:
        return

    base_segments = (
        Segment.objects.filter(recording_id__in=recording_ids)
        .select_related("recording", "recording__project", "recording__species")
        .order_by("recording_id", "onset", "id")
    )

    chunk: list = []
    chunk_size = 1000

    def _flush_chunk(seg_chunk):
        seg_ids = [s.id for s in seg_chunk]
        labels_by_seg_scheme: dict[tuple[int, int], SegmentLabel] = {}
        if schemes and seg_ids:
            for sl in SegmentLabel.objects.filter(segment_id__in=seg_ids, scheme__in=schemes):
                labels_by_seg_scheme[(sl.segment_id, sl.scheme_id)] = sl

        lines = []
        for seg in seg_chunk:
            rec = seg.recording
            row = [
                seg.id,
                rec.id,
                rec.name,
                rec.wav_file.name if rec.wav_file else "",
                rec.project.name if rec.project_id and rec.project else "",
                rec.species_display,
                seg.onset,
                seg.offset,
                round(float(seg.offset) - float(seg.onset), 6),
            ]
            for scheme in schemes:
                sl = labels_by_seg_scheme.get((seg.id, scheme.id))
                if sl:
                    row.extend(
                        [
                            sl.label_text,
                            round(float(sl.confidence), 4) if sl.confidence is not None else "",
                            sl.provenance,
                        ]
                    )
                else:
                    row.extend(["", "", ""])
            lines.append(_csv_line(row))
        return "".join(lines)

    for seg in base_segments.iterator(chunk_size=chunk_size):
        chunk.append(seg)
        if len(chunk) >= chunk_size:
            yield _flush_chunk(chunk)
            chunk.clear()

    if chunk:
        yield _flush_chunk(chunk)
