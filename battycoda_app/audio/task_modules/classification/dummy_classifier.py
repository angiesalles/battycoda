"""
Dummy classifier task.

Assigns equal probability to all labels without actual classification. Users run it to
turn segments into annotation tasks without a trained model, so it must be fast: rows are
written with bulk inserts, a chunk of segments at a time.
"""

from celery import shared_task
from django.db import transaction

from ..classification_utils import get_call_types, get_segments, update_classification_run_status

# Segments per bulk insert; bounds memory for recordings with many segments.
SEGMENT_CHUNK_SIZE = 1000


@shared_task(bind=True, name="battycoda_app.audio.task_modules.classification.dummy_classifier.run_dummy_classifier")
def run_dummy_classifier(self, classification_run_id):
    """
    Dummy classifier that assigns equal probability to all call types.
    This doesn't perform actual classification.

    Args:
        classification_run_id: ID of the ClassificationRun model

    Returns:
        dict: Result of the dummy classification process
    """
    from battycoda_app.models.classification import CallProbability, ClassificationResult, ClassificationRun

    try:
        classification_run = ClassificationRun.objects.select_related("segmentation__recording").get(
            id=classification_run_id
        )

        update_classification_run_status(classification_run, "in_progress", progress=0)

        recording = classification_run.segmentation.recording
        segments, seg_error = get_segments(
            recording,
            classification_run.segmentation,
            segment_filter=classification_run.segment_filter,
        )
        if not segments:
            update_classification_run_status(classification_run, "failed", seg_error)
            return {"status": "error", "message": seg_error}

        calls, call_error = get_call_types(classification_run.effective_label_scheme)
        if not calls:
            update_classification_run_status(classification_run, "failed", call_error)
            return {"status": "error", "message": call_error}

        calls = list(calls)
        equal_probability = 1.0 / len(calls)

        segment_ids = list(segments.order_by("id").values_list("id", flat=True))
        total_segments = len(segment_ids)

        with transaction.atomic():
            for start in range(0, total_segments, SEGMENT_CHUNK_SIZE):
                chunk = segment_ids[start : start + SEGMENT_CHUNK_SIZE]
                results = ClassificationResult.objects.bulk_create(
                    [ClassificationResult(classification_run=classification_run, segment_id=sid) for sid in chunk]
                )
                CallProbability.objects.bulk_create(
                    [
                        CallProbability(classification_result=result, call=call, probability=equal_probability)
                        for result in results
                        for call in calls
                    ],
                    batch_size=SEGMENT_CHUNK_SIZE,
                )

        update_classification_run_status(classification_run, "completed", progress=100)

        return {
            "status": "success",
            "message": f"Successfully processed {total_segments} segments with dummy classifier",
            "classification_run_id": classification_run_id,
        }

    except Exception as e:
        classification_run = ClassificationRun.objects.get(id=classification_run_id)
        update_classification_run_status(classification_run, "failed", str(e))
        return {"status": "error", "message": str(e)}
