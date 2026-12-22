"""Views for importing segments from external data sources."""

from pathlib import Path

from django.conf import settings
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.db import transaction
from django.http import JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils.html import escape

from battycoda_app.audio.modules.file_utils import AudioDurationError, get_audio_duration, read_pickle_segments
from battycoda_app.models import Recording, Segment, Segmentation
from battycoda_app.utils_modules.label_import import save_imported_labels, save_source_recording


def _recording_duration(recording):
    if recording.duration is not None:
        return recording.duration
    if recording.spectrogram_file:
        h5_path = Path(settings.MEDIA_ROOT) / "spectrograms" / "recordings" / recording.spectrogram_file
        if h5_path.is_file():
            import h5py

            with h5py.File(h5_path, "r") as spectrogram:
                return float(spectrogram.attrs["duration"])
    # A new upload may not have finished background processing yet.
    if recording.wav_file:
        return get_audio_duration(recording.wav_file.path)
    return None


def _read_segments(recording, pickle_file):
    if not pickle_file:
        raise ValueError("Select a pickle file to upload.")
    if pickle_file.name.lower().endswith(".zip"):
        raise ValueError("Select one .pickle or .pkl file. Use Batch Upload for paired WAV and pickle ZIP archives.")
    try:
        duration = _recording_duration(recording)
    except AudioDurationError as exc:
        raise ValueError(
            "Could not read the recording duration. Check the WAV file before importing segments."
        ) from exc
    return read_pickle_segments(pickle_file, max_duration=duration)


@login_required
def upload_pickle_segments_view(request, recording_id=None, segmentation_id=None):
    """Import a new segmentation without overwriting previous annotations."""
    if segmentation_id is not None:
        recording = get_object_or_404(Recording, segmentations__id=segmentation_id)
    else:
        recording = get_object_or_404(Recording, id=recording_id)

    profile = request.user.profile
    if recording.created_by != request.user and (not profile.group or recording.group != profile.group):
        messages.error(request, "You don't have permission to add segments to this recording.")
        return redirect("battycoda_app:recording_detail", recording_id=recording.id)

    if request.method != "POST":
        return render(
            request,
            "segmentations/upload_pickle.html",
            {"recording": recording, "has_existing_segmentation": recording.segmentations.exists()},
        )

    is_ajax = request.headers.get("x-requested-with") == "XMLHttpRequest"
    try:
        onsets, offsets, labels, source_recording = _read_segments(recording, request.FILES.get("pickle_file"))
    except ValueError as exc:
        if is_ajax:
            return JsonResponse({"success": False, "error": str(exc)})
        # The toast renders HTML, and validation messages can contain the upload filename.
        messages.error(request, escape(str(exc)))
        return redirect("battycoda_app:upload_pickle_segments", recording_id=recording.id)

    with transaction.atomic():
        segmentation = Segmentation.objects.create(
            recording=recording,
            name="Pickle Import",
            status="completed",
            progress=100,
            segments_created=len(onsets),
            created_by=request.user,
        )
        # Resolve before committing so a broken link cannot leave a saved import behind.
        detail_url = reverse("battycoda_app:segmentation_detail", kwargs={"segmentation_id": segmentation.id})
        segments = []
        for i, (onset, offset) in enumerate(zip(onsets, offsets, strict=True), start=1):
            segment = Segment(
                recording=recording,
                segmentation=segmentation,
                name=f"Segment {i}",
                onset=onset,
                offset=offset,
                created_by=request.user,
            )
            segment.save(manual_edit=False)
            segments.append(segment)
        save_source_recording(recording, source_recording)
        label_result = save_imported_labels(segments, labels, recording.species, request.user)

    noun = "segment" if len(onsets) == 1 else "segments"
    message = f"Successfully created {len(onsets)} {noun} from the pickle file."
    if label_result.imported:
        message += f" Imported {label_result.imported} segment labels."
    if label_result.warning:
        # The toast renders HTML, and labels come from the uploaded file.
        message += f" {escape(label_result.warning)}"
    if is_ajax:
        return JsonResponse({"success": True, "message": message, "redirect_url": detail_url})
    messages.success(request, message)
    return redirect(detail_url)
