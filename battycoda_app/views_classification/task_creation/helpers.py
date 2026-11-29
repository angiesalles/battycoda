"""Helper functions for task batch creation."""

from django.db.models import OuterRef, Subquery

from battycoda_app.models.classification import CallProbability, ClassificationResult
from battycoda_app.models.task import Task, TaskBatch


def create_task_batch_helper(run, batch_name, description, created_by, group, max_confidence=None):
    """
    Helper function to create a task batch from a classification run.

    Args:
        run: ClassificationRun instance
        batch_name: Name for the task batch
        description: Description for the task batch
        created_by: User creating the batch
        group: Group for the batch
        max_confidence: Optional confidence threshold (tasks with higher confidence are filtered out)

    Returns:
        tuple: (batch, tasks_created, tasks_filtered) or (None, 0, 0) if no tasks created
    """
    recording = run.segmentation.recording
    target_scheme = run.effective_label_scheme
    if not target_scheme:
        raise ValueError("Cannot create task batch: classification run has no target Label Scheme.")

    batch = TaskBatch.objects.create(
        name=batch_name,
        description=description,
        created_by=created_by,
        wav_file_name=recording.wav_file.name if recording.wav_file else "",
        wav_file=recording.wav_file,
        species=target_scheme,
        project=recording.project,
        group=group,
        classification_run=run,
    )

    # Skip only segments that already have a Task for THIS LabelScheme (allows multi-axis batches per segment!)
    segments_with_tasks = set(
        Task.objects.filter(
            species=target_scheme,
            source_segment__classification_results__classification_run=run,
        ).values_list("source_segment_id", flat=True)
    )

    # Get the top probability for each result using a subquery (much faster than prefetch_related)
    top_prob_subquery = (
        CallProbability.objects.filter(classification_result=OuterRef("pk"))
        .order_by("-probability")
        .values("probability", "call__short_name")[:1]
    )

    # Fetch results with just the max probability annotated
    results = (
        ClassificationResult.objects.filter(classification_run=run)
        .select_related("segment")
        .annotate(
            top_probability=Subquery(top_prob_subquery.values("probability")),
            top_call=Subquery(top_prob_subquery.values("call__short_name")),
        )
    )

    tasks_to_create = []
    tasks_created = 0
    tasks_filtered = 0

    for result in results:
        segment = result.segment

        # Skip if segment already has a task (no DB query)
        if segment.id in segments_with_tasks:
            continue

        # Use the annotated top probability (already fetched from DB)
        if max_confidence is not None and result.top_probability and result.top_probability > max_confidence:
            tasks_filtered += 1
            continue

        task_data = Task(
            wav_file_name=recording.wav_file.name if recording.wav_file else "",
            onset=segment.onset,
            offset=segment.offset,
            species=target_scheme,
            project=recording.project,
            batch=batch,
            created_by=created_by,
            group=group,
            label=result.top_call or "",
            classification_result=result.top_call or "",
            confidence=result.top_probability,
            status="pending",
            source_segment=segment,
        )
        tasks_to_create.append(task_data)
        tasks_created += 1

    if tasks_created == 0:
        batch.delete()
        return None, 0, 0

    Task.objects.bulk_create(tasks_to_create)

    return batch, tasks_created, tasks_filtered
