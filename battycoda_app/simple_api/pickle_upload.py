"""
Pickle segmentation upload API views.
Handles uploading pickle files to create segmentations for existing recordings.
"""

from django.db import transaction
from django.http import JsonResponse
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_http_methods

from ..audio.utils import read_pickle_segments
from ..models import Recording, Segment, Segmentation
from ..utils_modules.label_import import save_imported_labels, save_source_recording
from .auth import api_key_required


@csrf_exempt
@require_http_methods(["POST"])
@api_key_required
def upload_pickle_segmentation(request, recording_id):
    """Upload a pickle file to create segmentation for an existing recording"""
    user = request.api_user

    try:
        # Get the recording
        recording = Recording.objects.get(id=recording_id)

        # Check permissions - user must be in same group or be the creator
        if recording.group != user.profile.group and recording.created_by != user:
            return JsonResponse(
                {"success": False, "error": "Permission denied: Cannot modify this recording"}, status=403
            )

        # Get the pickle file
        pickle_file = request.FILES.get("pickle_file")
        if not pickle_file:
            return JsonResponse({"success": False, "error": "Missing required field: pickle_file"}, status=400)

        # Optional segmentation name
        segmentation_name = request.POST.get("name", "API Pickle Upload")

        # Process the pickle file and create segmentation
        with transaction.atomic():
            try:
                # Get recording duration for validation
                recording_duration = None
                if recording.spectrogram_file:
                    import os

                    import h5py
                    from django.conf import settings

                    h5_path = os.path.join(
                        settings.MEDIA_ROOT, "spectrograms", "recordings", recording.spectrogram_file
                    )
                    if os.path.exists(h5_path):
                        with h5py.File(h5_path, "r") as f:
                            recording_duration = float(f.attrs["duration"])

                # Process the pickle file to extract onsets, offsets and labels with validation
                onsets, offsets, labels, source_recording = read_pickle_segments(
                    pickle_file, max_duration=recording_duration
                )

                # Create a new segmentation
                segmentation = Segmentation.objects.create(
                    recording=recording,
                    name=segmentation_name,
                    algorithm=None,  # Manual/imported segmentation
                    status="completed",
                    created_by=user,
                    segments_created=len(onsets),
                )

                # Create individual segments
                segments = []
                for i, (onset, offset) in enumerate(zip(onsets, offsets, strict=True)):
                    segments.append(
                        Segment.objects.create(
                            recording=recording,
                            segmentation=segmentation,
                            name=f"Segment {i + 1}",
                            onset=float(onset),
                            offset=float(offset),
                            created_by=user,
                        )
                    )

                # Update segments count
                segmentation.segments_created = len(segments)
                segmentation.save()
                save_source_recording(recording, source_recording)
                label_result = save_imported_labels(segments, labels, recording.species, user)

                return JsonResponse(
                    {
                        "success": True,
                        "recording": {"id": recording.id, "name": recording.name},
                        "segmentation": {
                            "id": segmentation.id,
                            "name": segmentation.name,
                            "segments_count": len(segments),
                            "labels_imported": label_result.imported,
                            "label_warning": label_result.warning,
                            "created_at": segmentation.created_at.isoformat(),
                        },
                    }
                )

            except Exception as pickle_error:
                return JsonResponse(
                    {"success": False, "error": f"Pickle file processing failed: {str(pickle_error)}"}, status=400
                )

    except Recording.DoesNotExist:
        return JsonResponse({"success": False, "error": f"Recording with ID {recording_id} not found"}, status=404)
    except Exception as e:
        return JsonResponse({"success": False, "error": f"Upload failed: {str(e)}"}, status=500)
