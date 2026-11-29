"""Cluster mapping and export operations."""

import json

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.http import JsonResponse, StreamingHttpResponse
from django.shortcuts import get_object_or_404, redirect
from django.views.decorators.http import require_POST

from ..models import Call
from ..models.classification import upsert_segment_label
from ..models.clustering import Cluster, ClusterCallMapping, ClusteringRun, SegmentCluster
from .permissions import check_clustering_permission


def _generate_clusters_csv(clustering_run):
    """Generator for streaming cluster CSV data."""
    is_project_scope = clustering_run.scope == "project"

    # Yield header
    if is_project_scope:
        yield "segment_id,recording_id,recording_name,segment_onset,segment_offset,cluster_id,cluster_label,confidence\n"
    else:
        yield "segment_id,segment_onset,segment_offset,cluster_id,cluster_label,confidence\n"

    # Stream data in chunks using iterator() for memory efficiency
    segment_clusters = (
        SegmentCluster.objects.filter(cluster__clustering_run=clustering_run)
        .select_related("segment", "segment__segmentation__recording", "cluster")
        .iterator(chunk_size=1000)
    )

    for sc in segment_clusters:
        segment = sc.segment
        cluster = sc.cluster
        if is_project_scope:
            recording = segment.segmentation.recording if segment.segmentation else None
            recording_id = recording.id if recording else ""
            recording_name = recording.name if recording else ""
            yield f'{segment.id},{recording_id},"{recording_name}",'
            yield f"{segment.onset},{segment.offset},{cluster.cluster_id},"
            yield f'"{cluster.label}",{sc.confidence}\n'
        else:
            yield f"{segment.id},{segment.onset},{segment.offset},{cluster.cluster_id},"
            yield f'"{cluster.label}",{sc.confidence}\n'


@login_required
def export_clusters(request, run_id):
    """Export cluster data as streaming CSV."""
    clustering_run = get_object_or_404(ClusteringRun, id=run_id)

    error = check_clustering_permission(
        request, clustering_run, error_message="You don't have permission to export this clustering run"
    )
    if error:
        return error

    if clustering_run.status != "completed":
        messages.error(request, "Clustering run is not yet completed")
        return redirect("battycoda_app:clustering_run_detail", run_id=clustering_run.id)

    response = StreamingHttpResponse(_generate_clusters_csv(clustering_run), content_type="text/csv")
    response["Content-Disposition"] = f'attachment; filename="clusters_{run_id}.csv"'
    return response


def _generate_mappings_csv(clustering_run):
    """Generator for streaming mappings CSV data."""
    yield "cluster_id,cluster_label,species_name,call_name,confidence\n"

    mappings = (
        ClusterCallMapping.objects.filter(cluster__clustering_run=clustering_run)
        .select_related("cluster", "call", "call__species")
        .iterator(chunk_size=500)
    )

    for mapping in mappings:
        cluster = mapping.cluster
        call = mapping.call
        yield f'{cluster.cluster_id},"{cluster.label}",'
        yield f'"{call.species.name}","{call.short_name}",{mapping.confidence}\n'


@login_required
def export_mappings(request, run_id):
    """Export cluster-call mappings as streaming CSV."""
    clustering_run = get_object_or_404(ClusteringRun, id=run_id)

    error = check_clustering_permission(
        request, clustering_run, error_message="You don't have permission to export this clustering run"
    )
    if error:
        return error

    response = StreamingHttpResponse(_generate_mappings_csv(clustering_run), content_type="text/csv")
    response["Content-Disposition"] = f'attachment; filename="mappings_{run_id}.csv"'
    return response


@login_required
@require_POST
def update_cluster_label(request):
    """API endpoint to update a cluster's label."""
    cluster_id = request.POST.get("cluster_id")
    label = request.POST.get("label")
    description = request.POST.get("description", "")

    if not cluster_id:
        return JsonResponse({"success": False, "error": "No cluster ID provided"})

    cluster = get_object_or_404(Cluster, id=cluster_id)

    error = check_clustering_permission(
        request, cluster, json_response=True, error_message="You don't have permission to edit this cluster"
    )
    if error:
        return error

    cluster.label = label
    cluster.description = description
    cluster.is_labeled = bool(label)
    cluster.save()

    return JsonResponse({"success": True, "message": "Cluster label updated"})


@login_required
@require_POST
def create_cluster_mapping(request):
    """API endpoint to create a new cluster-call mapping."""
    cluster_id = request.POST.get("cluster_id")
    call_id = request.POST.get("call_id")
    confidence = request.POST.get("confidence")
    notes = request.POST.get("notes", "")

    if not all([cluster_id, call_id, confidence]):
        return JsonResponse({"success": False, "error": "Missing required fields"})

    cluster = get_object_or_404(Cluster, id=cluster_id)
    call = get_object_or_404(Call, id=call_id)

    error = check_clustering_permission(
        request, cluster, json_response=True, error_message="You don't have permission to edit this cluster"
    )
    if error:
        return error

    existing_mapping = ClusterCallMapping.objects.filter(cluster=cluster, call=call).first()
    if existing_mapping:
        existing_mapping.confidence = float(confidence)
        existing_mapping.notes = notes
        existing_mapping.save()

        return JsonResponse(
            {
                "success": True,
                "message": "Mapping updated",
                "mapping_id": existing_mapping.id,
                "call_id": call.id,
                "new_count": ClusterCallMapping.objects.filter(call=call).count(),
            }
        )

    mapping = ClusterCallMapping.objects.create(
        cluster=cluster, call=call, confidence=float(confidence), notes=notes, created_by=request.user
    )

    return JsonResponse(
        {
            "success": True,
            "message": "Mapping created",
            "mapping_id": mapping.id,
            "call_id": call.id,
            "new_count": ClusterCallMapping.objects.filter(call=call).count(),
        }
    )


@login_required
@require_POST
def delete_cluster_mapping(request):
    """API endpoint to delete a cluster-call mapping."""
    mapping_id = request.POST.get("mapping_id")

    if not mapping_id:
        return JsonResponse({"success": False, "error": "No mapping ID provided"})

    mapping = get_object_or_404(ClusterCallMapping, id=mapping_id)

    error = check_clustering_permission(
        request, mapping, json_response=True, error_message="You don't have permission to delete this mapping"
    )
    if error:
        return error

    call_id = mapping.call.id

    mapping.delete()

    return JsonResponse(
        {
            "success": True,
            "message": "Mapping deleted",
            "call_id": call_id,
            "new_count": ClusterCallMapping.objects.filter(call_id=call_id).count(),
        }
    )


@login_required
@require_POST
def update_mapping_confidence(request):
    """API endpoint to update a mapping's confidence score."""
    mapping_id = request.POST.get("mapping_id")
    confidence = request.POST.get("confidence")

    if not all([mapping_id, confidence]):
        return JsonResponse({"success": False, "error": "Missing required fields"})

    mapping = get_object_or_404(ClusterCallMapping, id=mapping_id)

    error = check_clustering_permission(
        request, mapping, json_response=True, error_message="You don't have permission to edit this mapping"
    )
    if error:
        return error

    mapping.confidence = float(confidence)
    mapping.save()

    return JsonResponse({"success": True, "message": "Confidence updated"})


@login_required
@require_POST
def bulk_create_mappings(request):
    """API endpoint to create multiple cluster-call mappings at once."""
    try:
        data = json.loads(request.body)
    except json.JSONDecodeError:
        return JsonResponse({"success": False, "error": "Invalid JSON", "error_code": "INVALID_JSON"})

    cluster_ids = data.get("cluster_ids", [])
    call_id = data.get("call_id")
    confidence = data.get("confidence", 0.7)

    if not cluster_ids:
        return JsonResponse({"success": False, "error": "No cluster IDs provided", "error_code": "NO_CLUSTERS"})

    if not call_id:
        return JsonResponse({"success": False, "error": "No call ID provided", "error_code": "NO_CALL_ID"})

    try:
        call = Call.objects.get(id=call_id)
    except Call.DoesNotExist:
        return JsonResponse({"success": False, "error": "Call type not found", "error_code": "CALL_NOT_FOUND"})

    created_mappings = []
    errors = []

    for cluster_id in cluster_ids:
        try:
            cluster = Cluster.objects.get(id=cluster_id)

            # Permission check
            error = check_clustering_permission(request, cluster, json_response=True)
            if error:
                errors.append({"cluster_id": cluster_id, "error": "Permission denied", "error_code": "FORBIDDEN"})
                continue

            # Create or update mapping
            mapping, created = ClusterCallMapping.objects.update_or_create(
                cluster=cluster,
                call=call,
                defaults={"confidence": float(confidence), "created_by": request.user},
            )

            created_mappings.append({"mapping_id": mapping.id, "cluster_id": cluster_id, "created": created})

        except Cluster.DoesNotExist:
            errors.append({"cluster_id": cluster_id, "error": "Cluster not found", "error_code": "CLUSTER_NOT_FOUND"})

    return JsonResponse(
        {
            "success": True,
            "created_count": len(created_mappings),
            "mappings": created_mappings,
            "errors": errors,
            "call_id": call_id,
            "new_count": ClusterCallMapping.objects.filter(call=call).count(),
        }
    )


@login_required
@require_POST
def apply_cluster_mappings(request, run_id):
    """Explicitly apply ClusterCallMappings from a completed clustering run to SegmentLabel."""
    clustering_run = get_object_or_404(ClusteringRun, id=run_id)
    error = check_clustering_permission(
        request,
        clustering_run,
        error_message="You don't have permission to apply mappings for this clustering run",
    )
    if error:
        return error

    if clustering_run.status != "completed":
        messages.error(request, "Clustering run must be completed before applying mappings.")
        return redirect("battycoda_app:clustering_run_detail", run_id=clustering_run.id)

    mappings = list(
        ClusterCallMapping.objects.filter(cluster__clustering_run=clustering_run)
        .select_related("call", "call__species", "cluster")
        .order_by("-confidence", "id")
    )
    if not mappings:
        messages.warning(request, "No cluster-to-label mappings exist yet. Map clusters first.")
        return redirect("battycoda_app:clustering_run_detail", run_id=clustering_run.id)

    # Keep highest-confidence mapping per (cluster_id, scheme_id)
    best_mapping_by_cluster_scheme: dict[tuple[int, int], ClusterCallMapping] = {}
    for m in mappings:
        key = (m.cluster_id, m.call.species_id)
        if key not in best_mapping_by_cluster_scheme:
            best_mapping_by_cluster_scheme[key] = m

    applied = 0
    protected = 0
    mapped_cluster_ids = {cid for cid, _ in best_mapping_by_cluster_scheme}
    seg_clusters = SegmentCluster.objects.filter(cluster_id__in=mapped_cluster_ids).iterator(chunk_size=1000)

    for sc in seg_clusters:
        for (cid, scheme_id), m in best_mapping_by_cluster_scheme.items():
            if cid != sc.cluster_id:
                continue
            combined_conf = round(float(m.confidence or 1.0) * float(sc.confidence or 1.0), 4)
            _, updated = upsert_segment_label(
                segment_id=sc.segment_id,
                scheme_id=scheme_id,
                label_id=m.call_id,
                label_text=m.call.short_name,
                confidence=combined_conf,
                provenance="cluster_mapping",
                updated_by_id=request.user.id,
                overwrite_human=False,
            )
            if updated:
                applied += 1
            else:
                protected += 1

    msg = f"Applied {applied} cluster-mapped label(s) to Segment Labels."
    if protected:
        msg += f" Preserved {protected} existing human annotation(s)."
    messages.success(request, msg)
    return redirect("battycoda_app:clustering_run_detail", run_id=clustering_run.id)
