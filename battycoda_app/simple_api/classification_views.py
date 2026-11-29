"""
Classification API views for multi-axis and cascaded classification workflows.
"""

from django.db.models import OuterRef, Q, Subquery
from django.http import JsonResponse
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_http_methods

from ..models.classification import CallProbability, ClassificationResult, ClassificationRun, Classifier
from ..models.organization import Species
from ..views_classification.results_application import apply_run_predictions_to_segment_labels
from .auth import api_key_required


def _get_result_summary(run):
    """Get label counts for a completed classification run."""
    if run.status != "completed":
        return {}

    top_prob = (
        CallProbability.objects.filter(classification_result=OuterRef("pk"))
        .order_by("-probability")
        .values("call__short_name")[:1]
    )

    results_with_top = (
        ClassificationResult.objects.filter(classification_run=run)
        .annotate(top_call_name=Subquery(top_prob))
        .values_list("top_call_name", flat=True)
    )

    call_counts = {}
    for call_name in results_with_top:
        if call_name:
            call_counts[call_name] = call_counts.get(call_name, 0) + 1

    return call_counts


@require_http_methods(["GET"])
@api_key_required
def simple_classifiers_list(request):
    """List available classifiers and their output LabelScheme metadata."""
    user = request.api_user
    user_group = user.profile.group

    if user_group:
        classifiers = (
            Classifier.objects.filter(Q(group=user_group) | Q(group__isnull=True))
            .filter(is_active=True)
            .select_related("species")
            .order_by("name")
        )
    else:
        classifiers = (
            Classifier.objects.filter(Q(created_by=user) | Q(group__isnull=True))
            .filter(is_active=True)
            .select_related("species")
            .order_by("name")
        )

    classifiers_data = []
    for classifier in classifiers:
        scheme = classifier.species
        classifiers_data.append(
            {
                "id": classifier.id,
                "name": classifier.name,
                "description": classifier.description,
                "species_name": scheme.name if scheme else "Generic / Multi-scheme",
                "species_id": scheme.id if scheme else None,
                "label_scheme_id": scheme.id if scheme else None,
                "label_scheme_name": scheme.name if scheme else None,
                "dimension": scheme.dimension if scheme else None,
                "axis_label": scheme.effective_axis_label if scheme else None,
                "expected_taxon": classifier.expected_taxon,
                "response_format": classifier.response_format,
            }
        )

    return JsonResponse({"success": True, "classifiers": classifiers_data, "count": len(classifiers_data)})


@csrf_exempt
@require_http_methods(["POST"])
@api_key_required
def simple_start_classification(request, segmentation_id):
    """Start classification on a segmentation (supports multi-axis schemes and cascaded segment_filter)."""
    user = request.api_user

    if not user.profile.group:
        return JsonResponse(
            {"success": False, "error": "User must be assigned to a group to start classification"}, status=400
        )

    try:
        from ..models import Segmentation

        try:
            segmentation = Segmentation.objects.select_related("recording__species").get(id=segmentation_id)
        except Segmentation.DoesNotExist:
            return JsonResponse(
                {"success": False, "error": f"Segmentation with ID {segmentation_id} not found"}, status=404
            )

        recording = segmentation.recording
        user_group = user.profile.group
        if recording.created_by != user and (not user_group or recording.group != user_group):
            return JsonResponse(
                {"success": False, "error": "You do not have permission to classify this segmentation"}, status=403
            )

        classifier_id = request.POST.get("classifier_id")
        name = request.POST.get("name")
        raw_scheme_id = request.POST.get("label_scheme_id") or request.POST.get("target_scheme_id")

        if not classifier_id:
            return JsonResponse({"success": False, "error": "classifier_id is required"}, status=400)

        try:
            classifier_id = int(classifier_id)
            if user_group:
                classifier = Classifier.objects.select_related("species").get(
                    Q(id=classifier_id) & (Q(group=user_group) | Q(group__isnull=True)) & Q(is_active=True)
                )
            else:
                classifier = Classifier.objects.select_related("species").get(
                    Q(id=classifier_id) & (Q(created_by=user) | Q(group__isnull=True)) & Q(is_active=True)
                )
        except (ValueError, Classifier.DoesNotExist):
            return JsonResponse(
                {"success": False, "error": f"Classifier with ID {classifier_id} not found or not accessible"},
                status=400,
            )

        target_scheme = classifier.species
        if not target_scheme:
            if raw_scheme_id:
                try:
                    target_scheme = Species.objects.get(
                        Q(id=int(raw_scheme_id))
                        & (Q(is_system=True) | Q(group=user_group) | Q(group__isnull=True))
                    )
                except (ValueError, Species.DoesNotExist):
                    return JsonResponse(
                        {"success": False, "error": f"Label scheme {raw_scheme_id} not found or not accessible"},
                        status=400,
                    )
            else:
                target_scheme = recording.species

        if not target_scheme:
            return JsonResponse(
                {
                    "success": False,
                    "error": "label_scheme_id is required when running a generic classifier on an unattributed recording",
                },
                status=400,
            )

        # Optional cascaded segment_filter
        segment_filter = None
        filter_scheme_raw = (request.POST.get("filter_scheme_id") or "").strip()
        if filter_scheme_raw:
            try:
                filter_scheme_id = int(filter_scheme_raw)
            except ValueError:
                return JsonResponse({"success": False, "error": "Invalid filter_scheme_id"}, status=400)
            include_labels_raw = (request.POST.get("include_labels") or "").strip()
            include_labels = [x.strip() for x in include_labels_raw.split(",") if x.strip()]
            min_conf_raw = (request.POST.get("min_confidence") or "").strip()
            segment_filter = {"filter_scheme_id": filter_scheme_id}
            if include_labels:
                segment_filter["include_labels"] = include_labels
            if min_conf_raw:
                try:
                    min_conf = float(min_conf_raw)
                    if not (0.0 <= min_conf <= 1.0):
                        raise ValueError("out of range")
                    segment_filter["min_confidence"] = min_conf
                except ValueError:
                    return JsonResponse(
                        {"success": False, "error": "min_confidence must be between 0 and 1"},
                        status=400,
                    )

        if not name:
            from datetime import datetime

            timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
            name = f"{classifier.name}_on_{recording.name}_{timestamp}"

        classification_run = ClassificationRun.objects.create(
            name=name,
            segmentation=segmentation,
            created_by=user,
            group=user_group,
            algorithm_type=classifier.response_format,
            classifier=classifier,
            label_scheme=target_scheme,
            segment_filter=segment_filter,
            status="queued",
            progress=0,
        )

        from battycoda_app.audio.task_modules.queue_processor import queue_classification_run

        task = queue_classification_run.delay(classification_run.id)
        classification_run.task_id = task.id
        classification_run.save(update_fields=["task_id"])

        return JsonResponse(
            {
                "success": True,
                "message": f"Classification started using {classifier.name}",
                "classification_run": {
                    "id": classification_run.id,
                    "name": classification_run.name,
                    "status": classification_run.status,
                    "classifier_name": classifier.name,
                    "label_scheme_id": target_scheme.id,
                    "label_scheme_name": target_scheme.name,
                    "axis_label": target_scheme.effective_axis_label,
                    "segment_filter": segment_filter,
                    "recording_name": recording.name,
                    "task_id": task.id,
                    "created_at": classification_run.created_at.isoformat(),
                },
            }
        )

    except Exception as e:
        return JsonResponse({"success": False, "error": f"Failed to start classification: {str(e)}"}, status=500)


@csrf_exempt
@require_http_methods(["POST"])
@api_key_required
def simple_apply_classification_results(request, run_id):
    """Explicitly apply predictions >= threshold from a completed run into SegmentLabel."""
    user = request.api_user
    user_group = user.profile.group

    try:
        run = ClassificationRun.objects.get(id=run_id)
    except ClassificationRun.DoesNotExist:
        return JsonResponse({"success": False, "error": f"Classification run {run_id} not found"}, status=404)

    if run.created_by != user and (not user_group or run.group != user_group):
        return JsonResponse({"success": False, "error": "Permission denied"}, status=403)

    if run.status != "completed":
        return JsonResponse(
            {"success": False, "error": "Classification run must be completed before applying results"},
            status=400,
        )

    raw_threshold = request.POST.get("threshold") or request.GET.get("threshold") or "0.70"
    try:
        threshold = float(raw_threshold)
        if not (0.0 <= threshold <= 1.0):
            raise ValueError("out of range")
    except ValueError:
        return JsonResponse({"success": False, "error": "threshold must be between 0 and 1"}, status=400)

    applied_count, skipped_low, protected_human = apply_run_predictions_to_segment_labels(run, threshold, user)
    target_scheme = run.effective_label_scheme
    return JsonResponse(
        {
            "success": True,
            "run_id": run.id,
            "label_scheme_id": target_scheme.id if target_scheme else None,
            "axis_label": target_scheme.effective_axis_label if target_scheme else None,
            "threshold": threshold,
            "applied_count": applied_count,
            "skipped_low_confidence": skipped_low,
            "protected_human_annotations": protected_human,
        }
    )


@require_http_methods(["GET"])
@api_key_required
def simple_classification_runs_list(request):
    """List classification runs and their status."""
    user = request.api_user
    user_group = user.profile.group

    if user_group:
        runs = ClassificationRun.objects.filter(group=user_group)
    else:
        runs = ClassificationRun.objects.filter(created_by=user)

    runs = runs.select_related(
        "classifier",
        "label_scheme",
        "segmentation__recording__species",
        "segmentation__recording__project",
        "created_by",
    ).order_by("-created_at")

    recording_id = request.GET.get("recording_id")
    if recording_id:
        try:
            runs = runs.filter(segmentation__recording_id=int(recording_id))
        except (ValueError, TypeError):
            return JsonResponse({"success": False, "error": "Invalid recording_id format"}, status=400)

    project_id = request.GET.get("project_id")
    if project_id:
        try:
            runs = runs.filter(segmentation__recording__project_id=int(project_id))
        except (ValueError, TypeError):
            return JsonResponse({"success": False, "error": "Invalid project_id format"}, status=400)

    runs_data = []
    for run in runs:
        rec = run.segmentation.recording if run.segmentation else None
        rec_species = rec.species if rec else None
        scheme = run.effective_label_scheme
        runs_data.append(
            {
                "id": run.id,
                "name": run.name,
                "status": run.status,
                "progress": run.progress,
                "classifier_name": run.classifier.name if run.classifier else None,
                "classifier_id": run.classifier_id,
                "label_scheme_id": scheme.id if scheme else None,
                "label_scheme_name": scheme.name if scheme else None,
                "axis_label": scheme.effective_axis_label if scheme else None,
                "segment_filter": run.segment_filter,
                "recording_name": rec.name if rec else None,
                "recording_id": rec.id if rec else None,
                "segmentation_id": run.segmentation_id,
                "segmentation_name": run.segmentation.name if run.segmentation else None,
                "project_name": rec.project.name if rec and rec.project else None,
                "project_id": rec.project_id if rec else None,
                "species_name": rec_species.name if rec_species else None,
                "species_id": rec_species.id if rec_species else None,
                "created_at": run.created_at.isoformat(),
                "created_by": run.created_by.username,
                "error_message": run.error_message,
                "result_summary": _get_result_summary(run),
            }
        )

    return JsonResponse({"success": True, "classification_runs": runs_data, "count": len(runs_data)})
