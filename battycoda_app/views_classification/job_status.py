"""Views for classifier training job status, details, and management.

This module provides views for viewing, monitoring, and managing classifier training jobs.
"""

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.http import HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render

from battycoda_app.audio.task_modules.cnn.evaluation import format_confusion_matrix_csv
from battycoda_app.models.classification import ClassifierTrainingJob


@login_required
def classifier_training_job_detail_view(request, job_id):
    """Display details about a classifier training job."""
    job = get_object_or_404(ClassifierTrainingJob, id=job_id)

    # Check if user has permission
    profile = request.user.profile
    if job.created_by != request.user and (not profile.group or job.group != profile.group):
        messages.error(request, "You don't have permission to view this classifier training job.")
        return redirect("battycoda_app:classifier_list")

    # Build the labeled-task set the classifier was trained on. For batch jobs
    # this is the batch; for species jobs we aggregate all labeled tasks for the
    # species (parameters["species_id"] is set by job_creation.py).
    from django.db.models import Count

    from battycoda_app.models.organization import Species
    from battycoda_app.models.task import Task

    labeled_tasks = None
    species = None

    if job.task_batch:
        labeled_tasks = job.task_batch.tasks.filter(is_done=True, label__isnull=False).exclude(label="")
    elif job.parameters and job.parameters.get("species_id"):
        species = Species.objects.filter(id=job.parameters["species_id"]).first()
        if species:
            labeled_tasks = Task.objects.filter(species=species, is_done=True, label__isnull=False).exclude(label="")

    label_distribution = []
    if labeled_tasks is not None:
        # Single GROUP BY query (matters for species with tens of thousands of tasks).
        counts = list(
            labeled_tasks.values("label").annotate(count=Count("id")).order_by("-count").values_list("label", "count")
        )
        total = sum(c for _, c in counts) or 1
        label_distribution = [(label, count, count * 100.0 / total) for label, count in counts]

    confusion_labels = []
    confusion_rows = []
    if job.metrics and isinstance(job.metrics.get("confusion_matrix"), dict):
        cm = job.metrics["confusion_matrix"]
        confusion_labels = list(cm.get("labels") or [])
        matrix = cm.get("matrix") or []
        for row_idx, label in enumerate(confusion_labels):
            row_vals = matrix[row_idx] if row_idx < len(matrix) else [0] * len(confusion_labels)
            cells = [{"count": c, "is_diagonal": col_idx == row_idx} for col_idx, c in enumerate(row_vals)]
            confusion_rows.append({"predicted_label": label, "cells": cells, "row_total": sum(row_vals)})

    context = {
        "job": job,
        "task_batch": job.task_batch,
        "species": species,
        "labeled_tasks": labeled_tasks,
        "label_distribution": label_distribution,
        "confusion_labels": confusion_labels,
        "confusion_rows": confusion_rows,
    }

    return render(request, "classification/classifier_job_detail.html", context)


@login_required
def download_confusion_matrix_csv_view(request, job_id):
    """Download the held-out test confusion matrix of a completed CNN training job as CSV."""
    job = get_object_or_404(ClassifierTrainingJob, id=job_id)

    profile = request.user.profile
    if job.created_by != request.user and (not profile.group or job.group != profile.group):
        messages.error(request, "You don't have permission to access this training job.")
        return redirect("battycoda_app:classifier_list")

    cm = (job.metrics or {}).get("confusion_matrix") if job.metrics else None
    if not isinstance(cm, dict) or not cm.get("labels"):
        messages.error(request, "No confusion matrix is available for this training job.")
        return redirect("battycoda_app:classifier_training_job_detail", job_id=job.id)

    csv_content = format_confusion_matrix_csv(cm)
    response = HttpResponse(csv_content, content_type="text/csv")
    response["Content-Disposition"] = f'attachment; filename="confusion_matrix_job_{job.id}.csv"'
    return response


@login_required
def classifier_training_job_status_view(request, job_id):
    """Return the current status of a classifier training job as JSON."""
    job = get_object_or_404(ClassifierTrainingJob, id=job_id)

    # Check if user has permission
    profile = request.user.profile
    if job.created_by != request.user and (not profile.group or job.group != profile.group):
        return JsonResponse({"success": False, "error": "Permission denied"})

    # Return basic status information for the job
    data = {
        "success": True,
        "status": job.status,
        "progress": job.progress,
        "error": job.error_message,
        "classifier_id": job.classifier.id if job.classifier else None,
    }

    return JsonResponse(data)


@login_required
def delete_classifier_training_job_view(request, job_id):
    """Delete a classifier training job."""
    job = get_object_or_404(ClassifierTrainingJob, id=job_id)

    # Check if user has permission
    profile = request.user.profile
    if job.created_by != request.user and (not profile.group or job.group != profile.group):
        messages.error(request, "You don't have permission to delete this classifier training job.")
        return redirect("battycoda_app:classifier_list")

    if request.method == "POST":
        # Check if we should also delete the resulting classifier
        delete_classifier = request.POST.get("delete_classifier") == "on"

        # Store classifier for potential deletion
        classifier = job.classifier

        # Store name for confirmation message
        job_name = job.name

        # Delete the job
        job.delete()

        # Also delete the classifier if requested and it exists
        if delete_classifier and classifier:
            classifier.delete()
            messages.success(
                request, f"Classifier training job '{job_name}' and its associated classifier have been deleted."
            )
        else:
            messages.success(request, f"Classifier training job '{job_name}' has been deleted.")

        return redirect("battycoda_app:classifier_list")

    # For GET requests, show confirmation page
    return render(request, "classification/delete_classifier_job.html", {"job": job})
