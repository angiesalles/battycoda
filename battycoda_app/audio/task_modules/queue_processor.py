"""
Queue processor for managing sequential classification runs.

This module handles the database-based queue system to prevent
classification runs from running concurrently and causing resource conflicts.
Dummy classifier runs need no resources and are started without waiting.
"""

import logging

from celery import shared_task
from django.db import transaction

logger = logging.getLogger(__name__)

# Upper bound on dummy runs started per queue tick, so one tick stays short.
DUMMY_RUNS_PER_TICK = 500


def _start_queued_dummy_runs():
    """
    Start queued Dummy Classifier runs all at once.

    Dummy runs only write equal probabilities, so they skip the one-run-per-tick limit
    that protects the R server and CNN models. Returns the IDs of the runs started.
    """
    from ...models.classification import ClassificationRun
    from .classification.dummy_classifier import run_dummy_classifier
    from .classification_utils import DUMMY_CLASSIFIER_NAME

    with transaction.atomic():
        run_ids = list(
            ClassificationRun.objects.select_for_update(skip_locked=True, of=("self",))
            .filter(status="queued", classifier__name=DUMMY_CLASSIFIER_NAME)
            .order_by("created_at")
            .values_list("id", flat=True)[:DUMMY_RUNS_PER_TICK]
        )
        ClassificationRun.objects.filter(id__in=run_ids).update(status="pending")

    started = []
    for run_id in run_ids:
        try:
            run_dummy_classifier.delay(run_id)
            started.append(run_id)
        except Exception as task_error:
            ClassificationRun.objects.filter(id=run_id).update(
                status="failed", error_message=f"Failed to start classification task: {task_error}"
            )
            logger.error(f"Error starting dummy classifier for run {run_id}: {task_error}")
    return started


@shared_task(bind=True, name="battycoda_app.audio.task_modules.queue_processor.process_classification_queue")
def process_classification_queue(self):
    """
    Process the classification queue: start all queued dummy runs, then pick up
    the oldest other queued ClassificationRun (one per tick).

    This task should be run periodically (e.g., every 30 seconds) to
    ensure queued classification runs are processed.
    """
    from ...models.classification import ClassificationRun
    from .classification_utils import is_dummy_classifier

    try:
        dummy_run_ids = _start_queued_dummy_runs()
        if dummy_run_ids:
            logger.info(f"Started {len(dummy_run_ids)} queued dummy classifier runs")

        # Get the next queued run to process
        with transaction.atomic():
            # Use select_for_update to prevent race conditions
            queued_run = (
                ClassificationRun.objects.select_for_update(skip_locked=True)
                .filter(status="queued")
                .order_by("created_at")
                .first()
            )

            if not queued_run:
                if dummy_run_ids:
                    return {"status": "success", "message": f"Started {len(dummy_run_ids)} dummy classifier runs"}
                return {"status": "success", "message": "No queued runs found"}

            # Mark as pending before processing
            queued_run.status = "pending"
            queued_run.save(update_fields=["status"])

        # Now process this run outside the transaction
        logger.info(f"Processing queued classification run: {queued_run.id} - {queued_run.name}")

        try:
            # Choose the appropriate task based on classifier
            if queued_run.classifier and queued_run.classifier.is_cnn:
                from .cnn.predictor import run_cnn_classification

                result = run_cnn_classification.delay(queued_run.id)
            elif is_dummy_classifier(queued_run.classifier):
                # Use the dummy classifier task directly
                from .classification.dummy_classifier import run_dummy_classifier

                result = run_dummy_classifier.delay(queued_run.id)
            else:
                # For other classifiers, use the standard task
                from .classification.run_classification import run_call_classification

                result = run_call_classification.delay(queued_run.id)

            return {"status": "success", "message": f"Started processing run {queued_run.id}", "task_id": result.id}
        except Exception as task_error:
            # Failed to start the task - mark the run as failed
            queued_run.status = "failed"
            queued_run.error_message = f"Failed to start classification task: {str(task_error)}"
            queued_run.save(update_fields=["status", "error_message"])
            logger.error(f"Error starting task for run {queued_run.id}: {str(task_error)}")
            raise

    except Exception as e:
        logger.error(f"Error in queue processor: {str(e)}")
        return {"status": "error", "message": str(e)}


@shared_task(bind=True, name="battycoda_app.audio.task_modules.queue_processor.queue_classification_run")
def queue_classification_run(self, classification_run_id):
    """
    Add a ClassificationRun to the queue for processing.

    This is a lightweight task that just updates the status to "queued"
    and lets the queue processor handle the actual classification. Dummy
    classifier runs are instant, so they are run right here instead.

    Args:
        classification_run_id: ID of the ClassificationRun to queue
    """
    from ...models.classification import ClassificationRun
    from .classification.dummy_classifier import run_dummy_classifier
    from .classification_utils import is_dummy_classifier

    try:
        run = ClassificationRun.objects.select_related("classifier").get(id=classification_run_id)

        if is_dummy_classifier(run.classifier):
            # Claim it atomically: the queue processor may have started it already.
            if ClassificationRun.objects.filter(id=run.id, status="queued").update(status="pending"):
                return run_dummy_classifier(run.id)
            return {"status": "success", "message": f"Run {run.id} already started"}

        run.status = "queued"
        run.save(update_fields=["status"])

        logger.info(f"Queued classification run: {run.id} - {run.name}")

        return {"status": "success", "message": f"Run {run.id} queued for processing"}

    except ClassificationRun.DoesNotExist:
        error_msg = f"ClassificationRun {classification_run_id} not found"
        logger.error(error_msg)
        return {"status": "error", "message": error_msg}
    except Exception as e:
        error_msg = f"Error queuing run {classification_run_id}: {str(e)}"
        logger.error(error_msg)
        return {"status": "error", "message": error_msg}


@shared_task(bind=True, name="battycoda_app.audio.task_modules.queue_processor.get_queue_status")
def get_queue_status(self):
    """
    Get the current status of the classification queue.

    Returns information about queued, pending, and running classification runs.
    """
    from ...models.classification import ClassificationRun

    try:
        queued_count = ClassificationRun.objects.filter(status="queued").count()
        pending_count = ClassificationRun.objects.filter(status="pending").count()
        in_progress_count = ClassificationRun.objects.filter(status="in_progress").count()

        return {
            "status": "success",
            "queue_stats": {
                "queued": queued_count,
                "pending": pending_count,
                "in_progress": in_progress_count,
                "total_waiting": queued_count + pending_count,
            },
        }

    except Exception as e:
        return {"status": "error", "message": str(e)}
