"""Views for explicitly applying classification results to SegmentLabel."""

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.db import transaction
from django.db.models import OuterRef, Subquery
from django.shortcuts import get_object_or_404, redirect

from battycoda_app.models import Segment
from battycoda_app.models.classification import (
    CallProbability,
    ClassificationResult,
    ClassificationRun,
    upsert_segment_label,
)


def apply_run_predictions_to_segment_labels(run: ClassificationRun, threshold: float, user) -> tuple[int, int, int]:
    """Explicitly persist top predictions >= threshold into SegmentLabel (never overwriting human_task).

    Returns:
        tuple: (applied_count, skipped_low_conf, protected_human_count)
    """
    target_scheme = run.effective_label_scheme
    if not target_scheme:
        raise ValueError("Cannot apply results: this run has no associated Label Scheme.")

    top_prob_sq = CallProbability.objects.filter(classification_result=OuterRef("pk")).order_by("-probability")

    results = ClassificationResult.objects.filter(classification_run=run).annotate(
        top_prob=Subquery(top_prob_sq.values("probability")[:1]),
        top_call_id=Subquery(top_prob_sq.values("call_id")[:1]),
        top_call_name=Subquery(top_prob_sq.values("call__short_name")[:1]),
    )

    applied_count = 0
    skipped_low = 0
    protected_human = 0

    with transaction.atomic():
        for res in results:
            if res.top_prob is None or not res.top_call_name or float(res.top_prob) < threshold:
                skipped_low += 1
                continue

            _, updated = upsert_segment_label(
                segment_id=res.segment_id,
                scheme_id=target_scheme.id,
                label_id=res.top_call_id,
                label_text=res.top_call_name,
                confidence=float(res.top_prob),
                provenance="auto_accepted",
                source_result_id=res.id,
                updated_by_id=user.id if user else None,
                overwrite_human=False,
            )
            if updated:
                applied_count += 1
            else:
                protected_human += 1

    return applied_count, skipped_low, protected_human


@login_required
def apply_classification_results_view(request, run_id, segment_id=None):
    """Explicitly apply automated classification results to SegmentLabel."""
    run = get_object_or_404(ClassificationRun, id=run_id)

    profile = request.user.profile
    if run.created_by != request.user and (not profile.group or run.group != profile.group):
        messages.error(request, "You don't have permission to apply classification results.")
        return redirect("battycoda_app:classification_home")

    if run.status != "completed":
        messages.error(request, "Cannot apply results from an incomplete classification run.")
        return redirect("battycoda_app:classification_run_detail", run_id=run_id)

    target_scheme = run.effective_label_scheme
    if not target_scheme:
        messages.error(request, "This classification run has no target Label Scheme configured.")
        return redirect("battycoda_app:classification_run_detail", run_id=run_id)

    if segment_id:
        segment = get_object_or_404(Segment, id=segment_id)
        if segment.recording_id != run.segmentation.recording_id:
            messages.error(request, "Segment does not belong to this classification run's recording.")
            return redirect("battycoda_app:classification_run_detail", run_id=run_id)

        try:
            result = ClassificationResult.objects.get(classification_run=run, segment=segment)
            top_probability = (
                CallProbability.objects.filter(classification_result=result)
                .select_related("call")
                .order_by("-probability")
                .first()
            )
            if top_probability and top_probability.call and top_probability.probability > 0:
                _, updated = upsert_segment_label(
                    segment_id=segment.id,
                    scheme_id=target_scheme.id,
                    label_id=top_probability.call_id,
                    label_text=top_probability.call.short_name,
                    confidence=float(top_probability.probability),
                    provenance="auto_accepted",
                    source_result_id=result.id,
                    updated_by_id=request.user.id,
                    overwrite_human=False,
                )
                if updated:
                    messages.success(
                        request,
                        f"Applied {target_scheme.effective_axis_label}='{top_probability.call.short_name}' "
                        f"({top_probability.probability * 100:.1f}%) to Segment #{segment.id}.",
                    )
                else:
                    messages.info(
                        request,
                        f"Segment #{segment.id} already has a human annotation for {target_scheme.name} (preserved).",
                    )
            else:
                messages.error(request, "No probability data found for this segment.")
        except ClassificationResult.DoesNotExist:
            messages.error(request, "No classification result found for this segment.")

        return redirect("battycoda_app:classification_run_detail", run_id=run_id)

    raw_threshold = request.POST.get("threshold") or request.GET.get("threshold") or "0.70"
    try:
        threshold = float(raw_threshold)
        if not (0.0 <= threshold <= 1.0):
            raise ValueError("Threshold out of range")
    except ValueError:
        messages.error(request, "Confidence threshold must be a number between 0 and 1.")
        return redirect("battycoda_app:classification_run_detail", run_id=run_id)

    applied_count, skipped_low, protected_human = apply_run_predictions_to_segment_labels(run, threshold, request.user)
    msg = (
        f"Applied {applied_count} '{target_scheme.name}' ({target_scheme.effective_axis_label}) segment label(s) "
        f"at confidence >= {threshold:.2f}."
    )
    if skipped_low:
        msg += f" Skipped {skipped_low} below threshold."
    if protected_human:
        msg += f" Preserved {protected_human} existing human annotation(s)."
    messages.success(request, msg)
    return redirect("battycoda_app:classification_run_detail", run_id=run_id)
