"""
Data listing and multi-axis segment export API views for label schemes, projects, and recordings.
"""

from django.db.models import Count, Q
from django.http import JsonResponse, StreamingHttpResponse
from django.views.decorators.http import require_http_methods

from ..models import Project, Recording, Segment
from ..models.classification import SegmentLabel
from ..models.organization import Species
from ..utils_modules.task_export_utils import generate_wide_segments_csv_rows
from .auth import api_key_required


@require_http_methods(["GET"])
@api_key_required
def simple_species_list(request):
    """List all Label Schemes (and legacy Species) available to the user."""
    user = request.api_user
    user_group = user.profile.group

    if user_group:
        schemes = Species.objects.filter(Q(group=user_group) | Q(group__isnull=True) | Q(is_system=True))
    else:
        schemes = Species.objects.filter(Q(created_by=user) | Q(group__isnull=True) | Q(is_system=True))

    dimension = (request.GET.get("dimension") or "").strip()
    if dimension and dimension != "all":
        schemes = schemes.filter(dimension=dimension)

    schemes = schemes.prefetch_related("calls").order_by("name")

    schemes_data = []
    for s in schemes:
        labels = [
            {
                "id": c.id,
                "short_name": c.short_name,
                "long_name": c.long_name,
                "linked_scheme_id": c.linked_scheme_id,
            }
            for c in s.calls.all()
        ]
        schemes_data.append(
            {
                "id": s.id,
                "name": s.name,
                "description": s.description,
                "dimension": s.dimension,
                "axis_label": s.effective_axis_label,
                "subject_taxon": s.subject_taxon,
                "is_system": s.is_system,
                "labels": labels,
            }
        )

    return JsonResponse(
        {
            "success": True,
            "species": schemes_data,
            "label_schemes": schemes_data,
            "count": len(schemes_data),
        }
    )


@require_http_methods(["GET"])
@api_key_required
def simple_projects_list(request):
    """List all projects available to the user."""
    user = request.api_user
    user_group = user.profile.group

    if user_group:
        projects = Project.objects.filter(group=user_group)
    else:
        projects = Project.objects.filter(created_by=user)

    projects_data = []
    for p in projects:
        species_counts = (
            p.recordings.filter(species__isnull=False)
            .values("species__id", "species__name")
            .annotate(count=Count("id"))
            .order_by("-count")
        )
        primary_species = species_counts.first()

        projects_data.append(
            {
                "id": p.id,
                "name": p.name,
                "description": p.description,
                "species_name": primary_species["species__name"] if primary_species else "Unknown / Mixed",
                "species_id": primary_species["species__id"] if primary_species else None,
                "recording_count": p.recordings.count(),
            }
        )

    return JsonResponse({"success": True, "projects": projects_data, "count": len(projects_data)})


@require_http_methods(["GET"])
@api_key_required
def simple_recordings_list(request):
    """List all recordings available to the user."""
    user = request.api_user
    user_group = user.profile.group

    if user_group:
        recordings = Recording.objects.filter(group=user_group).select_related("species", "project").order_by("-created_at")
    else:
        recordings = Recording.objects.filter(created_by=user).select_related("species", "project").order_by("-created_at")

    project_id = request.GET.get("project_id")
    if project_id:
        try:
            project_id = int(project_id)
            recordings = recordings.filter(project_id=project_id)
        except (ValueError, TypeError):
            return JsonResponse({"success": False, "error": "Invalid project_id format"}, status=400)

    recordings_data = []
    for r in recordings:
        has_segmentation = r.segmentations.exists()
        recordings_data.append(
            {
                "id": r.id,
                "name": r.name,
                "duration": r.duration,
                "location": r.location,
                "recorded_date": r.recorded_date.isoformat() if r.recorded_date else None,
                "species_name": r.species.name if r.species else None,
                "species_id": r.species_id,
                "recording_scope": r.recording_scope,
                "subject_taxon": r.subject_taxon,
                "project_name": r.project.name if r.project else "",
                "project_id": r.project_id,
                "created_at": r.created_at.isoformat(),
                "has_segmentation": has_segmentation,
                "segmentation_count": r.segmentations.count(),
            }
        )

    return JsonResponse({"success": True, "recordings": recordings_data, "count": len(recordings_data)})


@require_http_methods(["GET"])
@api_key_required
def simple_recording_segment_labels(request, recording_id):
    """Return all segments and their resolved multi-axis SegmentLabels for a recording."""
    user = request.api_user
    user_group = user.profile.group

    try:
        recording = Recording.objects.get(id=recording_id)
    except Recording.DoesNotExist:
        return JsonResponse({"success": False, "error": f"Recording with ID {recording_id} not found"}, status=404)

    if recording.created_by != user and (not user_group or recording.group != user_group):
        return JsonResponse({"success": False, "error": "Permission denied"}, status=403)

    segments = list(Segment.objects.filter(recording=recording).order_by("onset", "id"))
    labels_by_seg: dict[int, list[dict]] = {s.id: [] for s in segments}
    for sl in SegmentLabel.objects.filter(segment__recording=recording).select_related("scheme"):
        if sl.segment_id in labels_by_seg:
            labels_by_seg[sl.segment_id].append(
                {
                    "scheme_id": sl.scheme_id,
                    "scheme_name": sl.scheme.name,
                    "dimension": sl.scheme.dimension,
                    "axis_label": sl.scheme.effective_axis_label,
                    "label": sl.label_text,
                    "confidence": sl.confidence,
                    "provenance": sl.provenance,
                }
            )

    segments_data = [
        {
            "id": s.id,
            "segmentation_id": s.segmentation_id,
            "onset": s.onset,
            "offset": s.offset,
            "labels": labels_by_seg.get(s.id, []),
        }
        for s in segments
    ]
    return JsonResponse(
        {
            "success": True,
            "recording_id": recording.id,
            "recording_name": recording.name,
            "segments": segments_data,
            "count": len(segments_data),
        }
    )


@require_http_methods(["GET"])
@api_key_required
def simple_export_project_segments(request, project_id):
    """Stream wide multi-axis segment CSV for an accessible project."""
    user = request.api_user
    user_group = user.profile.group

    try:
        project = Project.objects.get(id=project_id)
    except Project.DoesNotExist:
        return JsonResponse({"success": False, "error": f"Project with ID {project_id} not found"}, status=404)

    if project.created_by != user and (not user_group or project.group != user_group):
        return JsonResponse({"success": False, "error": "Permission denied"}, status=403)

    recordings_qs = Recording.objects.filter(project=project)
    safe_name = "".join(c if c.isalnum() or c in "-_" else "_" for c in project.name)
    response = StreamingHttpResponse(
        generate_wide_segments_csv_rows(recordings_qs),
        content_type="text/csv",
    )
    response["Content-Disposition"] = f'attachment; filename="project_{project.id}_{safe_name}_segments_wide.csv"'
    return response
