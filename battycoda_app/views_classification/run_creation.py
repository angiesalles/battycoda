"""Classification run creation and management views."""

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.db import models
from django.http import JsonResponse
from django.shortcuts import get_object_or_404, redirect, render

from battycoda_app.models import Segmentation
from battycoda_app.models.classification import (
    CallProbability,
    ClassificationResult,
    ClassificationRun,
    Classifier,
    SegmentLabel,
)
from battycoda_app.models.organization import Species


def _accessible_classifiers_for_user(user):
    """Return all active classifiers accessible to the user, ordered by name."""
    profile = user.profile
    qs = Classifier.objects.filter(is_active=True).select_related("species")
    if profile.group:
        return qs.filter(models.Q(group=profile.group) | models.Q(group__isnull=True)).order_by("name")
    return qs.filter(models.Q(created_by=user) | models.Q(group__isnull=True)).order_by("name")


def _parse_segment_filter_from_post(request):
    """Build optional segment_filter dict from form POST fields."""
    filter_scheme_raw = (request.POST.get("filter_scheme_id") or "").strip()
    if not filter_scheme_raw:
        return None
    try:
        filter_scheme_id = int(filter_scheme_raw)
    except ValueError:
        raise ValueError("Invalid filter label scheme ID.") from None

    raw_labels = request.POST.getlist("filter_labels") or []
    csv_labels = (request.POST.get("filter_labels_text") or "").strip()
    if csv_labels:
        raw_labels.extend([x.strip() for x in csv_labels.split(",") if x.strip()])
    include_labels = list(dict.fromkeys([lbl.strip() for lbl in raw_labels if lbl.strip()]))

    min_conf_raw = (request.POST.get("filter_min_confidence") or "").strip()
    min_confidence = None
    if min_conf_raw:
        min_confidence = float(min_conf_raw)
        if not (0.0 <= min_confidence <= 1.0):
            raise ValueError("Filter minimum confidence must be between 0 and 1.")

    seg_filter = {"filter_scheme_id": filter_scheme_id}
    if include_labels:
        seg_filter["include_labels"] = include_labels
    if min_confidence is not None:
        seg_filter["min_confidence"] = min_confidence
    return seg_filter


@login_required
def create_classification_run_view(request, segmentation_id=None):
    """Create a new classification run for a specific segmentation (supports multi-axis & cascaded runs)."""
    if request.method == "POST":
        segmentation_id = request.POST.get("segmentation_id") or segmentation_id
        name = request.POST.get("name")
        classifier_id = request.POST.get("classifier_id")
        target_scheme_raw = (request.POST.get("target_scheme_id") or "").strip()

        if not segmentation_id:
            messages.error(request, "Segmentation ID is required")
            return redirect("battycoda_app:recording_list")

        segmentation = get_object_or_404(Segmentation, id=segmentation_id)

        profile = request.user.profile
        if segmentation.created_by != request.user and (
            not profile.group or segmentation.recording.group != profile.group
        ):
            messages.error(request, "You don't have permission to create a classification run for this segmentation.")
            return redirect("battycoda_app:recording_list")

        classifier = None
        if classifier_id:
            classifier = get_object_or_404(Classifier, id=classifier_id)
        else:
            try:
                classifier = Classifier.objects.get(name="R-direct Classifier")
            except Classifier.DoesNotExist:
                messages.error(request, "Default classifier not found. Please select a classifier.")
                return redirect(
                    "battycoda_app:create_classification_run_for_segmentation",
                    segmentation_id=segmentation_id,
                )

        # Resolve target LabelScheme: classifier's own scheme wins; otherwise explicit target_scheme_id or recording default
        target_scheme = classifier.species
        if not target_scheme:
            if target_scheme_raw:
                target_scheme = get_object_or_404(Species, id=int(target_scheme_raw))
            else:
                target_scheme = segmentation.recording.species

        if not target_scheme:
            error_msg = (
                "This recording has no default Label Scheme and the selected classifier is generic. "
                "Please choose a Target Label Scheme so BattyCoda knows which labels to assign."
            )
            if request.headers.get("x-requested-with") == "XMLHttpRequest":
                return JsonResponse({"success": False, "error": error_msg}, status=400)
            messages.error(request, error_msg)
            return redirect(
                "battycoda_app:create_classification_run_for_segmentation",
                segmentation_id=segmentation_id,
            )

        try:
            segment_filter = _parse_segment_filter_from_post(request)
        except ValueError as exc:
            if request.headers.get("x-requested-with") == "XMLHttpRequest":
                return JsonResponse({"success": False, "error": str(exc)}, status=400)
            messages.error(request, str(exc))
            return redirect(
                "battycoda_app:create_classification_run_for_segmentation",
                segmentation_id=segmentation_id,
            )

        try:
            run = ClassificationRun.objects.create(
                name=name or f"{classifier.name} on {segmentation.recording.name}",
                segmentation=segmentation,
                created_by=request.user,
                group=profile.group,
                algorithm_type=classifier.response_format,
                classifier=classifier,
                label_scheme=target_scheme,
                segment_filter=segment_filter,
                status="queued",
                progress=0.0,
            )

            from battycoda_app.audio.task_modules.queue_processor import queue_classification_run

            queue_classification_run.delay(run.id)

            if request.headers.get("x-requested-with") == "XMLHttpRequest":
                return JsonResponse({"success": True, "run_id": run.id})

            messages.success(request, "Classification run created successfully. Processing will begin shortly.")
            return redirect("battycoda_app:classification_run_detail", run_id=run.id)

        except Exception as e:
            if request.headers.get("x-requested-with") == "XMLHttpRequest":
                return JsonResponse({"success": False, "error": str(e)})

            messages.error(request, f"Error creating classification run: {str(e)}")
            return redirect("battycoda_app:recording_detail", recording_id=segmentation.recording.id)

    if segmentation_id:
        segmentation = get_object_or_404(Segmentation, id=segmentation_id)

        profile = request.user.profile
        if segmentation.created_by != request.user and (
            not profile.group or segmentation.recording.group != profile.group
        ):
            messages.error(request, "You don't have permission to create a classification run for this segmentation.")
            return redirect("battycoda_app:recording_list")

        recording = segmentation.recording
        recording_species = recording.species
        classifiers = _accessible_classifiers_for_user(request.user)

        if not classifiers.exists():
            messages.error(request, "No active classifiers available. Please train or upload a classifier first.")
            return redirect("battycoda_app:recording_detail", recording_id=recording.id)

        # Group classifiers into recommended vs all other schemes (Sex, Multi-Species, Custom, etc.)
        recommended_ids = set()
        for clf in classifiers:
            if not recording_species:
                if clf.species and clf.species.dimension == "species":
                    recommended_ids.add(clf.id)
            else:
                if clf.species_id == recording_species.id:
                    recommended_ids.add(clf.id)
                elif (
                    recording.subject_taxon
                    and clf.expected_taxon
                    and clf.expected_taxon.lower() == recording.subject_taxon.lower()
                ):
                    recommended_ids.add(clf.id)

        # Pre-selected cascade filter parameters from query string (e.g., from run_detail 1-click cascade)
        prefill_filter_scheme_id = (request.GET.get("filter_scheme_id") or "").strip()
        prefill_filter_label = (request.GET.get("filter_label") or "").strip()
        prefill_target_scheme_id = (request.GET.get("target_scheme_id") or "").strip()

        default_classifier = None
        if prefill_target_scheme_id:
            default_classifier = classifiers.filter(species_id=prefill_target_scheme_id).first()
        if not default_classifier and recording_species:
            default_classifier = classifiers.filter(species=recording_species).first()
        if not default_classifier:
            default_classifier = classifiers.filter(id__in=recommended_ids).first() or classifiers.first()

        # Schemes that already have applied/human SegmentLabels on this segmentation (for cascaded filtering)
        existing_filter_schemes = list(
            Species.objects.filter(segment_labels__segment__segmentation=segmentation).distinct().order_by("name")
        )
        available_schemes = Species.get_available_for_user(request.user)

        context = {
            "segmentation": segmentation,
            "classifiers": classifiers,
            "recommended_ids": recommended_ids,
            "recording_species": recording_species,
            "default_classifier": default_classifier,
            "available_schemes": available_schemes,
            "existing_filter_schemes": existing_filter_schemes,
            "prefill_filter_scheme_id": prefill_filter_scheme_id,
            "prefill_filter_label": prefill_filter_label,
        }

        return render(request, "classification/create_run.html", context)

    profile = request.user.profile

    if profile.group:
        if profile.is_current_group_admin:
            segmentations = Segmentation.objects.filter(
                recording__group=profile.group, recording__hidden=False, status="completed"
            ).order_by("-created_at")
        else:
            segmentations = Segmentation.objects.filter(
                created_by=request.user, recording__hidden=False, status="completed"
            ).order_by("-created_at")
    else:
        segmentations = Segmentation.objects.filter(
            created_by=request.user, recording__hidden=False, status="completed"
        ).order_by("-created_at")

    items = []
    for segmentation in segmentations:
        items.append(
            {
                "name": f"Segmentation #{segmentation.id} - {segmentation.recording.name}",
                "type_name": f"{segmentation.recording.species_display}",
                "count": segmentation.segments.count(),
                "created_at": segmentation.created_at,
                "detail_url": f"/recordings/{segmentation.recording.id}/segment/?segmentation_id={segmentation.id}",
                "action_url": f"/classification/runs/create/{segmentation.id}/",
            }
        )

    context = {
        "title": "Create Classification Run",
        "list_title": "Available Segmentation Runs",
        "action_text": "Create Run",
        "action_icon": "bolt",
        "parent_url": "battycoda_app:classification_home",
        "parent_name": "Classification",
        "th1": "Segmentation Run",
        "th2": "Default Scheme",
        "th3": "Segments",
        "show_count": True,
        "empty_message": "No segmentation runs available. You need to create segmentation runs first.",
        "create_url": "battycoda_app:batch_segmentation",
        "items": items,
    }

    return render(request, "classification/select_entity.html", context)


@login_required
def delete_classification_run_view(request, run_id):
    """Delete a classification run."""
    run = get_object_or_404(ClassificationRun, id=run_id)

    profile = request.user.profile
    if run.created_by != request.user and (not profile.group or run.group != profile.group):
        messages.error(request, "You don't have permission to delete this classification run.")
        return redirect("battycoda_app:classification_home")

    if request.method == "POST":
        SegmentLabel.objects.filter(
            source_result__classification_run=run,
            provenance="auto_accepted",
        ).delete()
        CallProbability.objects.filter(classification_result__classification_run=run).delete()
        ClassificationResult.objects.filter(classification_run=run).delete()

        run_name = run.name
        run.delete()

        messages.success(request, f"Classification run '{run_name}' has been deleted.")
        return redirect("battycoda_app:classification_home")

    return render(request, "classification/delete_run.html", {"run": run})
