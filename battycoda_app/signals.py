from django.db import transaction
from django.db.models.signals import post_save, pre_save
from django.dispatch import receiver

from .audio.task_modules.spectrogram.hdf5_generation import generate_recording_spectrogram
from .models import (
    ClassificationRun,
    ClassifierTrainingJob,
    Notification,
    Recording,
    Segmentation,
    SpectrogramJob,
)
from .tasks import calculate_audio_duration


@receiver(post_save, sender=Recording)
def trigger_audio_info_calculation(sender, instance, **kwargs):
    """
    Signal handler to asynchronously calculate audio duration and sample rate after a recording is saved

    Only triggers when the file_ready flag is set to True, ensuring the file is fully committed
    to disk before trying to access it.
    """
    # Skip if both duration and sample rate are already set
    if instance.duration and instance.sample_rate:
        return

    # Only process recordings where file_ready is True
    if not instance.file_ready:
        return

    # Defer until after the enclosing transaction (if any) commits, so the
    # Celery worker can find the recording row.
    recording_id = instance.id
    transaction.on_commit(lambda: calculate_audio_duration.delay(recording_id))


@receiver(post_save, sender=Recording)
def trigger_spectrogram_generation(sender, instance, **kwargs):
    """
    Signal handler to create a background job for generating HDF5 spectrogram when a recording is created
    """
    # Only process recordings where file_ready is True
    if not instance.file_ready:
        return

    # Skip if spectrogram job already exists for this recording
    if SpectrogramJob.objects.filter(recording=instance).exists():
        return

    # Create a job and trigger generation in the background
    job = SpectrogramJob.objects.create(
        recording=instance,
        name=f"Spectrogram for {instance.name}",
        status="pending",
        created_by=instance.created_by,
        group=instance.group,
    )

    # Defer until after the enclosing transaction (if any) commits, so the
    # Celery worker can find the recording row.
    recording_id = instance.id

    def queue_task():
        result = generate_recording_spectrogram.delay(recording_id)
        job.celery_task_id = result.id
        job.save(update_fields=["celery_task_id"])

    transaction.on_commit(queue_task)


@receiver(pre_save, sender=Segmentation)
@receiver(pre_save, sender=ClassificationRun)
@receiver(pre_save, sender=ClassifierTrainingJob)
def remember_previous_status(sender, instance, **kwargs):
    """Record the status stored before this save, so status notifications fire only on a change."""
    if instance.pk is None:
        instance._previous_status = None
    else:
        instance._previous_status = sender._base_manager.filter(pk=instance.pk).values_list("status", flat=True).first()


def _status_became_final(instance, created):
    """
    True if this save moved the job to completed or failed.

    Saves that leave the status unchanged (e.g. Segment.save() re-saving its segmentation,
    count updates) don't notify, and neither do records created already completed
    (imports, demo data).
    """
    if instance.status not in ("completed", "failed"):
        return False
    if created:
        return instance.status == "failed"
    return getattr(instance, "_previous_status", None) != instance.status


@receiver(post_save, sender=Segmentation)
def segmentation_status_changed(sender, instance, **kwargs):
    """
    Signal handler to create notifications when segmentation status changes to completed or failed
    """
    if not _status_became_final(instance, kwargs.get("created", False)):
        return

    if instance.status == "completed":
        # Create success notification
        Notification.add_segmentation_notification(user=instance.created_by, segmentation=instance, success=True)
    elif instance.status == "failed":
        # Create failure notification
        Notification.add_segmentation_notification(user=instance.created_by, segmentation=instance, success=False)


@receiver(post_save, sender=ClassificationRun)
def classification_run_status_changed(sender, instance, **kwargs):
    """
    Signal handler to create notifications when classification run status changes to completed or failed
    """
    if not _status_became_final(instance, kwargs.get("created", False)):
        return

    if instance.status == "completed":
        # Create success notification
        Notification.add_classification_notification(
            user=instance.created_by, classification_run=instance, success=True
        )
    elif instance.status == "failed":
        # Create failure notification
        Notification.add_classification_notification(
            user=instance.created_by, classification_run=instance, success=False
        )


@receiver(post_save, sender=ClassifierTrainingJob)
def training_job_status_changed(sender, instance, **kwargs):
    """
    Signal handler to create notifications when classifier training job status changes to completed or failed
    """
    if not _status_became_final(instance, kwargs.get("created", False)):
        return

    if instance.status == "completed":
        # Create success notification
        Notification.add_training_notification(user=instance.created_by, training_job=instance, success=True)
    elif instance.status == "failed":
        # Create failure notification
        Notification.add_training_notification(user=instance.created_by, training_job=instance, success=False)
