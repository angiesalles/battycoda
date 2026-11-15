"""Shared helpers for parsing and validating 1D-CNN training form parameters."""

from django.db import models

from battycoda_app.audio.task_modules.cnn import CNN_ARCHITECTURE_CHOICES, CNN_SPLIT_MODE_CHOICES
from battycoda_app.models.classification import CNN_CLASSIFICATION_TASK, Classifier


def get_accessible_cnn_classifiers(user):
    """Return active 1D-CNN Classifier records accessible to `user` for fine-tuning."""
    profile = user.profile
    cnn_q = models.Q(celery_task=CNN_CLASSIFICATION_TASK) | models.Q(model_file__iendswith=".keras")

    if profile.group:
        if profile.is_current_group_admin:
            owner_q = models.Q(group=profile.group) | models.Q(group__isnull=True)
        else:
            owner_q = models.Q(group=profile.group, created_by=user) | models.Q(group__isnull=True)
    else:
        owner_q = models.Q(created_by=user) | models.Q(group__isnull=True)

    return (
        Classifier.objects.filter(is_active=True)
        .filter(cnn_q)
        .filter(owner_q)
        .select_related("species")
        .order_by("-created_at")
    )


def get_cnn_template_context(user) -> dict:
    """Return shared template context entries for CNN training forms."""
    return {
        "cnn_classifiers": get_accessible_cnn_classifiers(user),
        "cnn_architecture_choices": CNN_ARCHITECTURE_CHOICES,
        "cnn_split_mode_choices": CNN_SPLIT_MODE_CHOICES,
    }


def _parse_int_list(raw_values: list[str]) -> list[int]:
    parsed = []
    for item in raw_values:
        item = (item or "").strip()
        if not item:
            continue
        parsed.append(int(item))
    return parsed


def parse_cnn_training_parameters(
    request,
    user,
    default_split_mode: str = "recording_grouped",
    allow_batch_selection: bool = False,
    allowed_batch_ids: set[int] | None = None,
    allowed_project_ids: set[int] | None = None,
) -> tuple[dict, str | None]:
    """Parse and validate POST parameters when `algorithm_type == 'cnn'`.

    Returns:
        tuple: (params_dict, error_message_or_none)
    """
    cnn_mode = (request.POST.get("cnn_mode") or "scratch").strip().lower()
    if cnn_mode not in ("scratch", "finetune"):
        return {}, "Invalid CNN training mode."

    architecture = (request.POST.get("architecture") or "cnn_2layer").strip().lower()
    valid_presets = {key for key, _ in CNN_ARCHITECTURE_CHOICES}
    if cnn_mode == "scratch" and architecture not in valid_presets:
        return {}, "Invalid CNN architecture preset selected."

    base_classifier_id = None
    freeze_backbone = False
    if cnn_mode == "finetune":
        raw_base_id = (request.POST.get("base_classifier_id") or "").strip()
        if not raw_base_id:
            return {}, "Please select a base 1D-CNN classifier to fine-tune."
        try:
            parsed_base_id = int(raw_base_id)
        except ValueError:
            return {}, "Invalid base classifier ID."

        accessible = get_accessible_cnn_classifiers(user).filter(id=parsed_base_id).first()
        if not accessible:
            return {}, "Selected base CNN classifier does not exist or you do not have permission to use it."
        base_classifier_id = accessible.id
        freeze_backbone = request.POST.get("freeze_backbone") == "on"

    split_mode = (request.POST.get("split_mode") or default_split_mode).strip().lower()
    valid_splits = {key for key, _ in CNN_SPLIT_MODE_CHOICES}
    if split_mode not in valid_splits:
        return {}, "Invalid train/test split mode selected."

    if split_mode == "explicit_split" and not allow_batch_selection:
        return {}, "Explicit batch split is only available on species-level training."

    options_present = request.POST.get("cnn_options_present") == "1"
    if options_present:
        normalize_per_call = request.POST.get("normalize_per_call") == "on"
        use_class_weights = request.POST.get("use_class_weights") == "on"
    else:
        normalize_per_call = str(request.POST.get("normalize_per_call", "true")).lower() in ("1", "true", "on", "yes")
        use_class_weights = str(request.POST.get("use_class_weights", "true")).lower() in ("1", "true", "on", "yes")

    try:
        epochs = int(request.POST.get("epochs") or 30)
        batch_size = int(request.POST.get("batch_size") or 16)
        dropout = float(request.POST.get("dropout") or 0.0)
        pad_quantile_raw = float(request.POST.get("pad_quantile") or 98.0)
    except ValueError:
        return {}, "Invalid numeric value in CNN hyperparameters."

    if not (1 <= epochs <= 200):
        return {}, "Epochs must be between 1 and 200."
    if not (4 <= batch_size <= 128):
        return {}, "Batch size must be between 4 and 128."
    if not (0.0 <= dropout <= 0.5):
        return {}, "Dropout must be between 0.0 and 0.5."

    pad_quantile = pad_quantile_raw / 100.0 if pad_quantile_raw > 1.0 else pad_quantile_raw
    if not (0.50 <= pad_quantile <= 1.0):
        return {}, "Call length percentile must be between 50% and 100%."

    params = {
        "algorithm_type": "cnn",
        "cnn_mode": cnn_mode,
        "architecture": architecture,
        "base_classifier_id": base_classifier_id,
        "freeze_backbone": freeze_backbone,
        "split_mode": split_mode,
        "normalize_per_call": normalize_per_call,
        "use_class_weights": use_class_weights,
        "dropout": round(dropout, 3),
        "pad_quantile": round(pad_quantile, 4),
        "epochs": epochs,
        "batch_size": batch_size,
    }

    if allow_batch_selection:
        try:
            if split_mode == "explicit_split":
                train_batch_ids = _parse_int_list(request.POST.getlist("train_batch_ids"))
                test_batch_ids = _parse_int_list(request.POST.getlist("test_batch_ids"))
                if not train_batch_ids or not test_batch_ids:
                    return (
                        {},
                        "Explicit split requires selecting at least one training batch and one held-out test batch.",
                    )
                if set(train_batch_ids) & set(test_batch_ids):
                    return {}, "A task batch cannot be selected in both Training Batches and Held-Out Test Batches."
                if allowed_batch_ids is not None:
                    if not set(train_batch_ids).issubset(allowed_batch_ids) or not set(test_batch_ids).issubset(
                        allowed_batch_ids
                    ):
                        return {}, "One or more selected task batches are not accessible for this species."
                params["train_batch_ids"] = train_batch_ids
                params["test_batch_ids"] = test_batch_ids
            else:
                data_scope = (request.POST.get("data_scope") or "all").strip().lower()
                if data_scope == "selected_batches":
                    selected_batches = _parse_int_list(request.POST.getlist("selected_batch_ids"))
                    if not selected_batches:
                        return {}, "Please select at least one task batch when filtering by selected batches."
                    if allowed_batch_ids is not None and not set(selected_batches).issubset(allowed_batch_ids):
                        return {}, "One or more selected task batches are not accessible."
                    params["selected_batch_ids"] = selected_batches
                elif data_scope == "selected_projects":
                    selected_projects = _parse_int_list(request.POST.getlist("selected_project_ids"))
                    if not selected_projects:
                        return {}, "Please select at least one project when filtering by selected projects."
                    if allowed_project_ids is not None and not set(selected_projects).issubset(allowed_project_ids):
                        return {}, "One or more selected projects are not accessible."
                    params["selected_project_ids"] = selected_projects
        except ValueError:
            return {}, "Invalid batch or project selection."

    return params, None
