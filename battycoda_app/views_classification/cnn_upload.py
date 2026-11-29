"""Views for uploading pre-trained external `.keras` 1D-CNN classifiers."""

import hashlib
import json
import os
import shutil
import tempfile
import time

from django.conf import settings
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.shortcuts import get_object_or_404, redirect, render

from battycoda_app.audio.task_modules.cnn import SIDECAR_SCHEMA_VERSION
from battycoda_app.audio.task_modules.cnn.architectures import inspect_keras_model_file
from battycoda_app.audio.task_modules.cnn.preprocessing import save_sidecar_metadata
from battycoda_app.models.classification import CNN_CLASSIFICATION_TASK, Classifier
from battycoda_app.models.organization import Call, Species


def _parse_class_names(raw_text: str) -> list[str]:
    """Parse comma- or newline-separated call short names while preserving order."""
    tokens = []
    for line in (raw_text or "").replace("\r", "\n").split("\n"):
        for piece in line.split(","):
            cleaned = piece.strip()
            if cleaned:
                tokens.append(cleaned)
    return tokens


@login_required
def upload_cnn_classifier_view(request):
    """Upload a pre-trained Keras 3 `.keras` waveform classifier (from R keras3 or Python)."""
    profile = request.user.profile
    species_list = Species.get_available_for_user(request.user)

    species_calls_map: dict[str, list[str]] = {}
    for sp in species_list:
        calls = list(Call.objects.filter(species=sp).order_by("short_name").values_list("short_name", flat=True))
        species_calls_map[str(sp.id)] = calls

    if request.method == "POST":
        name = (request.POST.get("name") or "").strip()
        description = (request.POST.get("description") or "").strip()
        species_id = (request.POST.get("species_id") or "").strip()
        keras_upload = request.FILES.get("keras_file")
        sidecar_upload = request.FILES.get("sidecar_file")
        raw_class_names = (request.POST.get("class_names") or "").strip()
        raw_sample_rate = (request.POST.get("target_sample_rate") or "250000").strip()
        normalize_per_call = request.POST.get("normalize_per_call") == "on"

        if not name:
            messages.error(request, "Classifier name is required.")
            return redirect("battycoda_app:upload_cnn_classifier")

        if not species_id:
            messages.error(request, "Target species selection is required.")
            return redirect("battycoda_app:upload_cnn_classifier")

        species = get_object_or_404(Species, id=species_id)
        if not species.is_system and species.group and species.group != profile.group:
            messages.error(request, "You do not have permission to create a classifier for this species.")
            return redirect("battycoda_app:upload_cnn_classifier")

        if not keras_upload or not keras_upload.name.lower().endswith(".keras"):
            messages.error(request, "Please upload a valid Keras 3 archive ending in '.keras'.")
            return redirect("battycoda_app:upload_cnn_classifier")

        parsed_sidecar = {}
        if sidecar_upload:
            try:
                parsed_sidecar = json.loads(sidecar_upload.read().decode("utf-8"))
                if not isinstance(parsed_sidecar, dict):
                    raise ValueError("JSON root must be an object.")
            except Exception as exc:
                messages.error(request, f"Invalid sidecar JSON file: {exc}")
                return redirect("battycoda_app:upload_cnn_classifier")

        try:
            target_sample_rate = int(parsed_sidecar.get("target_sample_rate") or raw_sample_rate)
            if not (8000 <= target_sample_rate <= 1000000):
                raise ValueError("Sample rate must be between 8,000 Hz and 1,000,000 Hz.")
        except ValueError as exc:
            messages.error(request, f"Invalid sample rate: {exc}")
            return redirect("battycoda_app:upload_cnn_classifier")

        if "normalize_per_call" in parsed_sidecar and "normalize_per_call" not in request.POST:
            normalize_per_call = bool(parsed_sidecar["normalize_per_call"])

        tmp_path = None
        try:
            with tempfile.NamedTemporaryFile(suffix=".keras", delete=False) as tmp_file:
                tmp_path = tmp_file.name
                for chunk in keras_upload.chunks():
                    tmp_file.write(chunk)

            inspected = inspect_keras_model_file(tmp_path)
            max_len = int(inspected["max_len"])
            num_classes = int(inspected["num_classes"])

            if raw_class_names:
                class_names = _parse_class_names(raw_class_names)
            elif isinstance(parsed_sidecar.get("class_names"), list):
                class_names = [str(x).strip() for x in parsed_sidecar["class_names"] if str(x).strip()]
            else:
                class_names = []

            if len(class_names) != num_classes:
                messages.error(
                    request,
                    f"Model file outputs {num_classes} classes (input max_len={max_len}), "
                    f"but {len(class_names)} call type names were provided. "
                    f"Please list {num_classes} call short names in output index order (0..{num_classes - 1}).",
                )
                return redirect("battycoda_app:upload_cnn_classifier")

            if len(set(class_names)) != len(class_names):
                messages.error(request, "Duplicate call type names are not allowed in the class mapping.")
                return redirect("battycoda_app:upload_cnn_classifier")

            valid_species_calls = set(species_calls_map.get(str(species.id), []))
            if valid_species_calls:
                unknown = [c for c in class_names if c not in valid_species_calls]
                if unknown:
                    messages.error(
                        request,
                        f"Call types not defined on species '{species.name}': {', '.join(unknown)}. "
                        f"Available call short names: {', '.join(sorted(valid_species_calls))}.",
                    )
                    return redirect("battycoda_app:upload_cnn_classifier")

            model_dir = os.path.join(str(settings.MEDIA_ROOT), "models", "classifiers")
            os.makedirs(model_dir, exist_ok=True)
            digest = hashlib.md5(f"upload_{species.id}_{time.time_ns()}".encode()).hexdigest()[:10]
            dest_filename = f"uploaded_cnn_{digest}.keras"
            dest_path = os.path.join(model_dir, dest_filename)
            shutil.move(tmp_path, dest_path)
            tmp_path = None

            sidecar_metadata = {
                "schema_version": SIDECAR_SCHEMA_VERSION,
                "origin": "uploaded",
                "architecture": str(
                    parsed_sidecar.get("architecture") or inspected.get("model_name") or "uploaded_cnn"
                ),
                "target_sample_rate": target_sample_rate,
                "max_len": max_len,
                "normalize_per_call": normalize_per_call,
                "class_names": class_names,
                "species_id": species.id,
                "species_name": species.name,
                "label_scheme_id": species.id,
                "dimension": species.dimension,
                "axis_label": species.effective_axis_label,
                "original_filename": keras_upload.name,
            }
            save_sidecar_metadata(dest_path, sidecar_metadata)

            final_desc = description or (
                f"Uploaded 1D-CNN model ({keras_upload.name}, {max_len} samples @ {target_sample_rate} Hz, "
                f"{num_classes} call types)."
            )

            classifier = Classifier.objects.create(
                name=name,
                description=final_desc,
                response_format="full_probability",
                celery_task=CNN_CLASSIFICATION_TASK,
                service_url="",
                endpoint="",
                model_file=os.path.join("media", "models", "classifiers", dest_filename),
                species=species,
                is_active=True,
                created_by=request.user,
                group=profile.group,
            )

            messages.success(
                request,
                f"Uploaded pre-trained 1D-CNN '{classifier.name}' ({num_classes} call types, {max_len} samples).",
            )
            return redirect("battycoda_app:classifier_list")

        except Exception as exc:
            messages.error(request, f"Could not load '.keras' model: {exc}")
            return redirect("battycoda_app:upload_cnn_classifier")
        finally:
            if tmp_path and os.path.exists(tmp_path):
                try:
                    os.remove(tmp_path)
                except OSError:
                    pass

    context = {
        "species_list": species_list,
        "species_calls_json": json.dumps(species_calls_map),
    }
    return render(request, "classification/upload_cnn_classifier.html", context)
