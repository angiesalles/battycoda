from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.paginator import Paginator
from django.http import StreamingHttpResponse
from django.shortcuts import get_object_or_404, redirect, render

from .forms import ProjectForm
from .models.classification import SegmentLabel
from .models.organization import Project
from .models.recording import Recording
from .models.task import Task, TaskBatch
from .utils_modules.label_summary import summarize_labels
from .utils_modules.task_export_utils import generate_wide_segments_csv_rows

# Set up logging


@login_required
def project_list_view(request):
    """Display list of projects"""
    # Get the user's profile
    profile = request.user.profile

    # Filter projects by group if the user is in a group
    if profile.group:
        if profile.is_current_group_admin:
            # Admin sees all projects in their group
            project_list = Project.objects.filter(group=profile.group)
        else:
            # Regular user only sees projects in their group
            project_list = Project.objects.filter(group=profile.group)
    else:
        # If no group is assigned, show all projects (legacy behavior)
        project_list = Project.objects.all()

    context = {
        "project_list": project_list,
    }

    return render(request, "projects/project_list.html", context)


@login_required
def project_detail_view(request, project_id):
    """Display detail of a project"""
    project = get_object_or_404(Project, id=project_id)

    # Get tasks for this project
    tasks_list = Task.objects.filter(project=project).order_by("-created_at")

    # Paginate tasks
    tasks_paginator = Paginator(tasks_list, 50)
    tasks_page_number = request.GET.get("tasks_page", 1)
    tasks_page = tasks_paginator.get_page(tasks_page_number)

    # Get batches for this project
    batches_list = TaskBatch.objects.filter(project=project).order_by("-created_at")

    # Paginate batches
    batches_paginator = Paginator(batches_list, 50)
    batches_page_number = request.GET.get("batches_page", 1)
    batches_page = batches_paginator.get_page(batches_page_number)

    context = {
        "project": project,
        "tasks_page": tasks_page,
        "tasks_total": tasks_list.count(),
        "batches_page": batches_page,
        "batches_total": batches_list.count(),
        "label_summary": summarize_labels(SegmentLabel.objects.filter(segment__recording__project=project)),
    }

    return render(request, "projects/project_detail.html", context)


@login_required
def create_project_view(request):
    """Handle creation of a project"""
    if request.method == "POST":
        form = ProjectForm(request.POST)
        if form.is_valid():
            project = form.save(commit=False)
            project.created_by = request.user

            # Always set group to user's active group
            project.group = request.user.profile.group
            project.save()

            messages.success(request, "Project created successfully.")
            return redirect("battycoda_app:project_list")
    else:
        form = ProjectForm()

    context = {
        "form": form,
    }

    return render(request, "projects/create_project.html", context)


@login_required
def edit_project_view(request, project_id):
    """Handle editing of a project"""
    project = get_object_or_404(Project, id=project_id)

    # Only allow editing if the user is admin or in the same group
    if request.user.profile.is_current_group_admin or (
        request.user.profile.group and request.user.profile.group == project.group
    ):
        if request.method == "POST":
            form = ProjectForm(request.POST, instance=project)
            if form.is_valid():
                form.save()

                messages.success(request, "Project updated successfully.")
                return redirect("battycoda_app:project_detail", project_id=project.id)
        else:
            form = ProjectForm(instance=project)

        context = {
            "form": form,
            "project": project,
        }

        return render(request, "projects/edit_project.html", context)
    else:
        messages.error(request, "You do not have permission to edit this project.")
        return redirect("battycoda_app:project_list")


@login_required
def delete_project_view(request, project_id):
    """Delete a project and its associated data"""
    project = get_object_or_404(Project, id=project_id)

    # Check if the user has permission to delete this project
    profile = request.user.profile
    if profile.is_current_group_admin or (profile.group and project.group == profile.group):
        # Get counts of related objects for context
        task_count = Task.objects.filter(project=project).count()
        batch_count = TaskBatch.objects.filter(project=project).count()

        # Check if deletion is allowed (no tasks or batches associated)
        has_dependencies = task_count > 0 or batch_count > 0

        if request.method == "POST":
            # Check if force delete is requested
            force_delete = request.POST.get("force_delete") == "true"

            if has_dependencies and not force_delete:
                messages.error(
                    request,
                    "Cannot delete project with associated tasks or batches. Check the 'Force Delete' box to proceed.",
                )
                return redirect("battycoda_app:delete_project", project_id=project.id)

            try:
                from django.db import transaction

                with transaction.atomic():
                    # Store name for the success message
                    project_name = project.name

                    # Delete the project
                    project.delete()

                    messages.success(request, f"Successfully deleted project: {project_name}")
                    return redirect("battycoda_app:project_list")
            except Exception as e:
                messages.error(request, f"Failed to delete project: {str(e)}")

        context = {
            "project": project,
            "task_count": task_count,
            "batch_count": batch_count,
            "has_dependencies": has_dependencies,
        }

        return render(request, "projects/delete_project.html", context)
    else:
        messages.error(request, "You don't have permission to delete this project.")
        return redirect("battycoda_app:project_list")


@login_required
def export_project_segments_csv_view(request, project_id):
    """Stream a wide multi-axis CSV of all segments and resolved SegmentLabels in a project."""
    project = get_object_or_404(Project, id=project_id)
    profile = request.user.profile

    if not request.user.is_staff and project.created_by != request.user and (
        not profile.group or project.group != profile.group
    ):
        messages.error(request, "You don't have permission to export this project.")
        return redirect("battycoda_app:project_list")

    recordings_qs = Recording.objects.filter(project=project)
    safe_name = "".join(c if c.isalnum() or c in "-_" else "_" for c in project.name)
    response = StreamingHttpResponse(
        generate_wide_segments_csv_rows(recordings_qs),
        content_type="text/csv",
    )
    response["Content-Disposition"] = f'attachment; filename="project_{project.id}_{safe_name}_segments_wide.csv"'
    return response
