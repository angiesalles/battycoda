"""Views for creating classifier training jobs.

This module provides views for creating new classifier training jobs from task batches.
"""

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.db.models import Count, Q
from django.shortcuts import get_object_or_404, redirect, render

from battycoda_app.audio.task_modules.cnn.splitting import get_imported_labels
from battycoda_app.models.classification import Classifier, ClassifierTrainingJob
from battycoda_app.models.organization import Species
from battycoda_app.models.task import Task, TaskBatch

from .cnn_params import get_cnn_template_context, parse_cnn_training_parameters


@login_required
def classifier_list_view(request):
    """Redirect to classification dashboard with classifiers tab active."""
    from django.urls import reverse

    url = reverse("battycoda_app:classification_home")
    return redirect(f"{url}?tab=classifiers")


@login_required
def create_classifier_training_job_view(request, batch_id=None):
    """Create a new classifier training job from a task batch."""
    if request.method == "POST":
        batch_id = request.POST.get("batch_id") or batch_id
        name = request.POST.get("name")
        description = request.POST.get("description", "")
        response_format = request.POST.get("response_format", "full_probability")
        algorithm_type = request.POST.get("algorithm_type", "knn")

        # Include algorithm_type in parameters
        parameters = {"algorithm_type": algorithm_type}

        if not batch_id:
            messages.error(request, "Task batch ID is required")
            return redirect("battycoda_app:task_batch_list")

        # Get the task batch
        task_batch = get_object_or_404(TaskBatch, id=batch_id)

        # Check if user has permission
        profile = request.user.profile
        if task_batch.created_by != request.user and (not profile.group or task_batch.group != profile.group):
            messages.error(request, "You don't have permission to create a classifier from this task batch.")
            return redirect("battycoda_app:task_batch_list")

        # Check if the batch has enough labeled tasks
        labeled_task_count = task_batch.tasks.filter(is_done=True, label__isnull=False).exclude(label="").count()
        if labeled_task_count < 5:  # Arbitrary minimum for training
            messages.error(
                request,
                f"This batch only has {labeled_task_count} labeled tasks. At least 5 labeled tasks are required for training.",
            )
            return redirect("battycoda_app:task_batch_detail", batch_id=batch_id)

        if algorithm_type.lower() == "cnn":
            cnn_params, cnn_err = parse_cnn_training_parameters(
                request,
                request.user,
                default_split_mode="recording_grouped",
                allow_batch_selection=False,
            )
            if cnn_err:
                messages.error(request, cnn_err)
                return redirect("battycoda_app:create_classifier_training_job_for_batch", batch_id=batch_id)
            parameters = cnn_params
            response_format = "full_probability"

        # Create the training job
        try:
            job = ClassifierTrainingJob.objects.create(
                name=name or f"Classifier training for {task_batch.name}",
                description=description,
                task_batch=task_batch,
                created_by=request.user,
                group=profile.group,
                response_format=response_format,
                parameters=parameters,
                status="pending",
                progress=0.0,
            )

            # Launch the training task
            from battycoda_app.audio.task_modules.training_tasks import train_classifier

            train_classifier.delay(job.id)

            messages.success(request, "Classifier training job created successfully. Training will begin shortly.")
            return redirect("battycoda_app:classifier_training_job_detail", job_id=job.id)

        except Exception as e:
            messages.error(request, f"Error creating classifier training job: {str(e)}")
            return redirect("battycoda_app:task_batch_detail", batch_id=batch_id)

    # For GET requests, show the form
    if batch_id:
        task_batch = get_object_or_404(TaskBatch, id=batch_id)

        # Check if user has permission
        profile = request.user.profile
        if task_batch.created_by != request.user and (not profile.group or task_batch.group != profile.group):
            messages.error(request, "You don't have permission to create a classifier from this task batch.")
            return redirect("battycoda_app:task_batch_list")

        # Check for labeled tasks
        labeled_tasks = task_batch.tasks.filter(is_done=True, label__isnull=False)
        labeled_task_count = labeled_tasks.count()

        context = {
            "task_batch": task_batch,
            "labeled_task_count": labeled_task_count,
            "response_format_choices": Classifier.RESPONSE_FORMAT_CHOICES,
            "training_source_type": "batch",
            **get_cnn_template_context(request.user),
        }

        return render(request, "classification/create_classifier.html", context)

    # If no batch_id provided, show list of available task batches
    profile = request.user.profile

    # Filter task batches by group if the user is in a group
    if profile.group:
        if profile.is_current_group_admin:
            # Admin sees all task batches in their group
            task_batches = TaskBatch.objects.filter(group=profile.group).order_by("-created_at")
        else:
            # Regular user only sees their own task batches
            task_batches = TaskBatch.objects.filter(group=profile.group, created_by=request.user).order_by(
                "-created_at"
            )
    else:
        # Fallback to showing only user's task batches if no group is assigned
        task_batches = TaskBatch.objects.filter(created_by=request.user).order_by("-created_at")

    # Format data for the select_entity template
    items = []
    for batch in task_batches:
        labeled_count = batch.tasks.filter(is_done=True, label__isnull=False).count()
        total_count = batch.tasks.count()

        items.append(
            {
                "name": batch.name,
                "type_name": "Task Batch",
                "count": total_count,
                "labeled_count": labeled_count,  # Custom field for labeled tasks
                "created_at": batch.created_at,
                "detail_url": f"/tasks/batches/{batch.id}/",
                "action_url": f"/classification/classifiers/create/{batch.id}/",
                "disabled": labeled_count < 5,  # Disable if not enough labeled tasks
            }
        )

    context = {
        "title": "Create Classifier",
        "list_title": "Available Task Batches",
        "action_text": "Create Classifier",
        "action_icon": "brain",
        "parent_url": "battycoda_app:classifier_list",
        "parent_name": "Classifiers",
        "th1": "Batch Name",
        "th2": "Species",
        "th3": "Labeled/Total Tasks",
        "show_count": True,
        "info_message": "Select a task batch to use for training a classifier. The task batch must have labeled tasks.",
        "empty_message": "No task batches available.",
        "items": items,
    }

    return render(request, "classification/select_batch_for_classifier.html", context)


@login_required
def select_species_for_training_view(request):
    """List species available for training a classifier from all labeled data."""
    profile = request.user.profile
    species_list = Species.get_available_for_user(request.user)

    items = []
    for species in species_list:
        # Count labeled tasks for this species that belong to accessible batches
        if profile.group:
            labeled_count = (
                Task.objects.filter(species=species, is_done=True, label__isnull=False, group=profile.group)
                .exclude(label="")
                .count()
            )
            total_count = Task.objects.filter(species=species, group=profile.group).count()
        else:
            labeled_count = (
                Task.objects.filter(species=species, is_done=True, label__isnull=False, created_by=request.user)
                .exclude(label="")
                .count()
            )
            total_count = Task.objects.filter(species=species, created_by=request.user).count()

        imported_count = get_imported_labels(species, group=profile.group, user=request.user).count()
        labeled_count += imported_count
        total_count += imported_count
        if total_count == 0:
            continue

        items.append(
            {
                "name": species.name,
                "type_name": "Species",
                "count": total_count,
                "labeled_count": labeled_count,
                "created_at": species.created_at,
                "detail_url": f"/species/{species.id}/",
                "action_url": f"/classification/classifiers/create-from-species/{species.id}/",
                "disabled": labeled_count < 5,
            }
        )

    context = {
        "title": "Train Classifier from Species",
        "list_title": "Available Species",
        "action_text": "Train",
        "action_icon": "brain",
        "parent_url": "battycoda_app:classifier_list",
        "parent_name": "Classifiers",
        "th1": "Species",
        "th2": "Type",
        "th3": "Labeled/Total Calls",
        "show_count": True,
        "info_message": "Select a species to train a classifier using all labeled tasks and all imported labels for that species.",
        "empty_message": "No species with labeled calls found.",
        "items": items,
    }

    return render(request, "classification/select_batch_for_classifier.html", context)


@login_required
def create_classifier_from_species_view(request, species_id):
    """Create a classifier training job from all labeled data for a species."""
    species = get_object_or_404(Species, id=species_id)
    profile = request.user.profile

    # Permission check
    if not species.is_system and species.group and species.group != profile.group:
        messages.error(request, "You don't have permission to train a classifier for this species.")
        return redirect("battycoda_app:classifier_list")

    # Count labeled tasks
    if profile.group:
        labeled_tasks = Task.objects.filter(
            species=species, is_done=True, label__isnull=False, group=profile.group
        ).exclude(label="")
    else:
        labeled_tasks = Task.objects.filter(
            species=species, is_done=True, label__isnull=False, created_by=request.user
        ).exclude(label="")

    labeled_task_count = labeled_tasks.count()
    imported_labels = get_imported_labels(species, group=profile.group, user=request.user)
    imported_label_count = imported_labels.count()
    labeled_call_count = labeled_task_count + imported_label_count

    # Count distinct batches contributing data
    batch_count = labeled_tasks.values("batch").distinct().count()

    batch_filter = {"species": species}
    if profile.group:
        batch_filter["group"] = profile.group
    else:
        batch_filter["created_by"] = request.user

    species_batches = list(
        TaskBatch.objects.filter(**batch_filter)
        .annotate(
            labeled_count=Count(
                "tasks",
                filter=Q(tasks__is_done=True, tasks__label__isnull=False) & ~Q(tasks__label=""),
            )
        )
        .filter(labeled_count__gt=0)
        .select_related("project")
        .order_by("-created_at")
    )
    allowed_batch_ids = {b.id for b in species_batches}

    project_totals: dict[int, dict] = {}
    for batch in species_batches:
        if batch.project_id:
            entry = project_totals.setdefault(
                batch.project_id,
                {"id": batch.project_id, "name": batch.project.name, "labeled_count": 0, "batch_count": 0},
            )
            entry["labeled_count"] += batch.labeled_count
            entry["batch_count"] += 1
    for project_id, project_name, count in imported_labels.values_list(
        "segment__recording__project_id", "segment__recording__project__name"
    ).annotate(Count("id")):
        entry = project_totals.setdefault(
            project_id, {"id": project_id, "name": project_name, "labeled_count": 0, "batch_count": 0}
        )
        entry["labeled_count"] += count
    species_projects = sorted(project_totals.values(), key=lambda p: p["name"].lower())
    allowed_project_ids = set(project_totals.keys())

    if request.method == "POST":
        name = request.POST.get("name")
        description = request.POST.get("description", "")
        response_format = request.POST.get("response_format", "full_probability")
        algorithm_type = request.POST.get("algorithm_type", "knn")

        is_cnn = algorithm_type.lower() == "cnn"
        if is_cnn and labeled_call_count < 5:
            messages.error(request, "At least 5 labeled calls are required for training.")
            return redirect("battycoda_app:select_species_for_training")
        if not is_cnn and labeled_task_count < 5:
            messages.error(
                request,
                "KNN and LDA need at least 5 labeled annotation tasks. Choose 1D-CNN to train on imported labels.",
            )
            return redirect("battycoda_app:create_classifier_from_species", species_id=species_id)

        if is_cnn:
            cnn_params, cnn_err = parse_cnn_training_parameters(
                request,
                request.user,
                default_split_mode="recording_grouped",
                allow_batch_selection=True,
                allowed_batch_ids=allowed_batch_ids,
                allowed_project_ids=allowed_project_ids,
            )
            if cnn_err:
                messages.error(request, cnn_err)
                return redirect("battycoda_app:create_classifier_from_species", species_id=species_id)
            parameters = {**cnn_params, "species_id": species_id}
            response_format = "full_probability"
        else:
            parameters = {"algorithm_type": algorithm_type, "species_id": species_id}

        try:
            job = ClassifierTrainingJob.objects.create(
                name=name or f"Classifier for {species.name}",
                description=description,
                task_batch=None,
                created_by=request.user,
                group=profile.group,
                response_format=response_format,
                parameters=parameters,
                status="pending",
                progress=0.0,
            )

            from battycoda_app.audio.task_modules.training_tasks import train_classifier_from_species

            train_classifier_from_species.delay(job.id, species_id)

            messages.success(request, "Classifier training job created. Training will begin shortly.")
            return redirect("battycoda_app:classifier_training_job_detail", job_id=job.id)

        except Exception as e:
            messages.error(request, f"Error creating training job: {str(e)}")
            return redirect("battycoda_app:select_species_for_training")

    # GET: show the form
    context = {
        "species": species,
        "labeled_task_count": labeled_task_count,
        "imported_label_count": imported_label_count,
        "labeled_call_count": labeled_call_count,
        "batch_count": batch_count,
        "species_batches": species_batches,
        "species_projects": species_projects,
        "response_format_choices": Classifier.RESPONSE_FORMAT_CHOICES,
        "training_source_type": "species",
        **get_cnn_template_context(request.user),
    }

    return render(request, "classification/create_classifier_from_species.html", context)
