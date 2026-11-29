"""Clustering run creation views."""

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.http import JsonResponse
from django.shortcuts import get_object_or_404, redirect, render

from ..models import Project, Segmentation, Species
from ..models.clustering import ClusteringAlgorithm, ClusteringRun
from ..models.segmentation import Segment
from .helpers import get_available_algorithms
from .permissions import check_clustering_permission


@login_required
def create_clustering_run(request):
    """Form for creating a new clustering run."""
    group = request.user.profile.group

    # Get available segmentations
    if group:
        segmentations = Segmentation.objects.filter(recording__group=group, status="completed").order_by("-created_at")
        projects = Project.objects.filter(group=group).order_by("name")
    else:
        segmentations = Segmentation.objects.filter(created_by=request.user, status="completed").order_by("-created_at")
        projects = Project.objects.filter(created_by=request.user).order_by("name")

    # Get available algorithms
    algorithms = get_available_algorithms(request.user)

    if request.method == "POST":
        scope = request.POST.get("scope", "segmentation")
        segmentation_id = request.POST.get("segmentation")
        project_id = request.POST.get("project")
        species_id = request.POST.get("species")
        algorithm_id = request.POST.get("algorithm")
        name = request.POST.get("name")
        description = request.POST.get("description", "")
        n_clusters = request.POST.get("n_clusters")
        feature_method = request.POST.get("feature_method", "mfcc")
        batch_size = request.POST.get("batch_size", 500)

        # Validate required fields
        if not all([algorithm_id, name]):
            messages.error(request, "Please fill in all required fields")
            return redirect("battycoda_app:create_clustering_run")

        algorithm = get_object_or_404(ClusteringAlgorithm, id=algorithm_id)

        segmentation = None
        project = None
        species = None

        if scope == "project":
            # Project-level clustering
            if not project_id:
                messages.error(request, "Please select a project")
                return redirect("battycoda_app:create_clustering_run")

            project = get_object_or_404(Project, id=project_id)

            # Permission check
            if project.group != group:
                messages.error(request, "You don't have permission to cluster this project")
                return redirect("battycoda_app:create_clustering_run")

            # Ensure the project actually has recordings (including Unknown / Mixed recordings)
            if not project.recordings.exists():
                messages.error(request, "Project has no recordings")
                return redirect("battycoda_app:create_clustering_run")

            project_species = Species.objects.filter(recordings__project=project).distinct()
            has_unknown_recordings = project.recordings.filter(species__isnull=True).exists()

            # Optional scheme/species filter: "all" or empty clusters across the entire project
            if species_id and species_id != "all":
                species = get_object_or_404(Species, id=species_id)
                recordings_query = project.recordings.filter(species=species)
                if not recordings_query.exists():
                    messages.error(request, f"No recordings of {species.name} in this project")
                    return redirect("battycoda_app:create_clustering_run")
            elif project_species.count() == 1 and not has_unknown_recordings and species_id != "all":
                species = project_species.first()
                recordings_query = project.recordings.filter(species=species)
            else:
                species = None
                recordings_query = project.recordings.all()

            # Validation: Must have at least one completed segmentation
            completed_segs = Segmentation.objects.filter(recording__in=recordings_query, status="completed").count()
            if completed_segs == 0:
                messages.error(request, "No recordings have completed segmentations")
                return redirect("battycoda_app:create_clustering_run")

            # Count segments for warning
            segment_count = Segment.objects.filter(
                segmentation__recording__in=recordings_query, segmentation__status="completed"
            ).count()

            if segment_count > 10000:
                messages.warning(request, f"Large dataset ({segment_count} segments). This may take a while.")

        else:
            # Single-segmentation clustering
            if not segmentation_id:
                messages.error(request, "Please select a segmentation")
                return redirect("battycoda_app:create_clustering_run")

            segmentation = get_object_or_404(Segmentation, id=segmentation_id)

            # Validation: Segmentation must have at least one segment to cluster
            if not Segment.objects.filter(segmentation=segmentation).exists():
                messages.error(request, "The selected segmentation has no segments to cluster")
                return redirect("battycoda_app:create_clustering_run")

        # Create clustering run
        clustering_run = ClusteringRun.objects.create(
            name=name,
            description=description,
            scope=scope,
            segmentation=segmentation,
            project=project,
            species=species,
            algorithm=algorithm,
            n_clusters=int(n_clusters) if n_clusters else None,
            feature_extraction_method=feature_method,
            batch_size=int(batch_size) if batch_size else 500,
            created_by=request.user,
            group=group,
            status="pending",
            progress=0.0,
        )

        # Submit task by name — send_task doesn't require the task to be
        # imported in the web process, only registered in the worker.
        from celery import current_app

        task_name = algorithm.celery_task
        task = current_app.send_task(task_name, args=[clustering_run.id])

        clustering_run.task_id = task.id
        clustering_run.save()

        messages.success(request, f"Clustering run '{name}' created and submitted")
        return redirect("battycoda_app:clustering_run_detail", run_id=clustering_run.id)

    context = {
        "segmentations": segmentations,
        "projects": projects,
        "algorithms": algorithms,
    }
    return render(request, "clustering/create_run.html", context)


@login_required
def get_project_segment_count(request, project_id):
    """Return segment stats for a project, including species breakdown."""
    project = get_object_or_404(Project, id=project_id)

    # Permission check (using consistent pattern with staff bypass)
    error = check_clustering_permission(request, project, json_response=True)
    if error:
        return error

    # Optional species filter ("all" returns project-wide counts across all recordings)
    species_id = request.GET.get("species")

    if species_id == "all":
        recordings = project.recordings.all()
        segment_count = Segment.objects.filter(
            segmentation__recording__in=recordings, segmentation__status="completed"
        ).count()
        return JsonResponse(
            {
                "species_name": "All Recordings in Project",
                "recording_count": recordings.count(),
                "segment_count": segment_count,
                "warning": segment_count > 5000,
            }
        )

    if species_id:
        # Return stats for specific species
        species = get_object_or_404(Species, id=species_id)
        recordings = project.recordings.filter(species=species)
        segment_count = Segment.objects.filter(
            segmentation__recording__in=recordings, segmentation__status="completed"
        ).count()
        return JsonResponse(
            {
                "species_name": species.name,
                "recording_count": recordings.count(),
                "segment_count": segment_count,
                "warning": segment_count > 5000,
            }
        )

    # Return all species in project with counts, plus unknown/mixed stats
    species_list = []
    for species in Species.objects.filter(recordings__project=project).distinct():
        recordings = project.recordings.filter(species=species)
        rec_count = recordings.count()
        seg_count = Segment.objects.filter(
            segmentation__recording__in=recordings, segmentation__status="completed"
        ).count()
        species_list.append(
            {"id": species.id, "name": species.name, "recording_count": rec_count, "segment_count": seg_count}
        )

    unknown_recordings = project.recordings.filter(species__isnull=True)
    unknown_rec_count = unknown_recordings.count()
    unknown_seg_count = Segment.objects.filter(
        segmentation__recording__in=unknown_recordings, segmentation__status="completed"
    ).count()

    total_segments = sum(s["segment_count"] for s in species_list) + unknown_seg_count

    return JsonResponse(
        {
            "species": species_list,
            "unknown_recording_count": unknown_rec_count,
            "unknown_segment_count": unknown_seg_count,
            "total_recordings": project.recordings.count(),
            "segment_count": total_segments,
            "warning": total_segments > 5000,
        }
    )
