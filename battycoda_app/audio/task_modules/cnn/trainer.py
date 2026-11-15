"""End-to-end 1D-CNN training orchestrator for BattyCoda Celery workers."""

import hashlib
import logging
import os
import time
import uuid
from contextlib import contextmanager

import numpy as np
from django.conf import settings
from django.core.cache import cache

from battycoda_app.models.classification import CNN_CLASSIFICATION_TASK, Classifier, ClassifierTrainingJob
from battycoda_app.models.organization import Species
from battycoda_app.utils_modules.path_utils import get_local_tmp

from ..classification_utils import update_classification_run_status
from ..training_utils import cleanup_temp_dir
from . import DEFAULT_PAD_QUANTILE, SIDECAR_SCHEMA_VERSION
from .architectures import (
    build_cnn_model,
    build_finetuned_model,
    clear_keras_memory,
    compile_cnn_model,
    configure_keras_runtime,
    predict_memmap_probabilities,
    set_backbone_trainable,
)
from .evaluation import compute_evaluation_metrics
from .preprocessing import (
    build_memmap_py_dataset,
    load_sidecar_metadata,
    normalize_pad_quantile,
    resolve_model_file_path,
    save_sidecar_metadata,
    scan_sample_metadata,
    write_samples_to_memmap,
)
from .splitting import (
    SplitResult,
    collect_samples_for_species,
    collect_samples_from_batch,
    collect_samples_from_folder,
    split_samples,
)

logger = logging.getLogger(__name__)

CNN_TRAINING_LOCK_KEY = "battycoda:cnn_training_lock"
CNN_TRAINING_LOCK_TTL = 7200  # 2 hours max lock hold


@contextmanager
def _acquire_cnn_training_lock(training_job: ClassifierTrainingJob, max_wait_seconds: int = 3600):
    """Serialize CNN training runs so concurrent jobs do not compete for RAM/CPU on t3.large."""
    token = f"{training_job.id}:{uuid.uuid4().hex}"
    waited = 0
    acquired = False

    try:
        while waited < max_wait_seconds:
            try:
                if cache.add(CNN_TRAINING_LOCK_KEY, token, timeout=CNN_TRAINING_LOCK_TTL):
                    acquired = True
                    break
            except Exception as cache_err:
                logger.warning("Cache lock unavailable (%s); proceeding without lock.", cache_err)
                break

            if waited == 0:
                update_classification_run_status(
                    training_job,
                    "in_progress",
                    message="Queued behind an active CNN training job...",
                    progress=5.0,
                )
            time.sleep(2)
            waited += 2

        yield
    finally:
        if acquired:
            try:
                if cache.get(CNN_TRAINING_LOCK_KEY) == token:
                    cache.delete(CNN_TRAINING_LOCK_KEY)
            except Exception:
                pass


def _build_cnn_model_paths(identifier: str) -> tuple[str, str]:
    """Generate destination `.keras` full path and filename in `media/models/classifiers/`."""
    model_dir = os.path.join(str(settings.MEDIA_ROOT), "models", "classifiers")
    os.makedirs(model_dir, exist_ok=True)
    digest = hashlib.md5(f"{identifier}_{time.time_ns()}".encode()).hexdigest()[:10]
    filename = f"classifier_{digest}_{identifier}.keras"
    return os.path.join(model_dir, filename), filename


def _compute_class_weights(y_train_int: np.ndarray, num_classes: int) -> dict[int, float]:
    """Compute inverse-frequency class weights matching Raven's `max(counts) / counts`."""
    counts = np.bincount(y_train_int, minlength=num_classes)
    max_count = float(np.max(counts)) if counts.size > 0 else 1.0
    return {i: (max_count / float(c) if c > 0 else 1.0) for i, c in enumerate(counts)}


def _build_epoch_progress_callback(training_job: ClassifierTrainingJob, total_epochs: int, epoch_offset: int = 0):
    """Build a Keras Callback that updates `ClassifierTrainingJob` progress after each epoch."""
    keras, _ = configure_keras_runtime()

    class JobProgressCallback(keras.callbacks.Callback):
        def on_epoch_end(self, epoch, logs=None):
            logs = logs or {}
            completed_epochs = epoch_offset + epoch + 1
            pct = 60.0 + 30.0 * min(1.0, completed_epochs / max(1, total_epochs))
            loss_val = logs.get("loss")
            acc_val = logs.get("accuracy")
            details = f"Training CNN epoch {completed_epochs}/{total_epochs}"
            if isinstance(loss_val, (int, float)) and isinstance(acc_val, (int, float)):
                details += f" — loss: {loss_val:.4f}, accuracy: {acc_val * 100.0:.1f}%"
            update_classification_run_status(training_job, "in_progress", message=details, progress=round(pct, 1))

    return JobProgressCallback()


def _collect_and_split(
    training_job: ClassifierTrainingJob,
    params: dict,
    species_id: int | None,
) -> tuple[Species, object | None, str, SplitResult, int]:
    """Collect labeled waveform references for batch, folder, or species job and split into train/test."""
    split_mode = (params.get("split_mode") or "recording_grouped").strip().lower()
    seed = int(params.get("seed", 42))

    if training_job.task_batch_id:
        task_batch = training_job.task_batch
        species = task_batch.species
        samples = collect_samples_from_batch(task_batch)
        split_res = split_samples(samples, split_mode=split_mode, seed=seed)
        return species, task_batch, task_batch.name, split_res, len(samples)

    if params.get("training_data_folder"):
        resolved_species_id = species_id or params.get("species_id")
        species = Species.objects.get(id=resolved_species_id)
        folder_path = params["training_data_folder"]
        samples = collect_samples_from_folder(folder_path)
        folder_split_mode = (
            split_mode if split_mode in ("stratified_random", "recording_grouped") else "stratified_random"
        )
        split_res = split_samples(samples, split_mode=folder_split_mode, seed=seed)
        return species, None, os.path.basename(folder_path.rstrip("/")), split_res, len(samples)

    resolved_species_id = species_id or params.get("species_id")
    if not resolved_species_id:
        raise ValueError("Species ID is required for CNN species training.")
    species = Species.objects.get(id=resolved_species_id)
    max_samples = int(params.get("max_samples", 5000))

    if split_mode == "explicit_split":
        train_batch_ids = [int(x) for x in (params.get("train_batch_ids") or [])]
        test_batch_ids = [int(x) for x in (params.get("test_batch_ids") or [])]
        train_project_ids = [int(x) for x in (params.get("train_project_ids") or [])]
        test_project_ids = [int(x) for x in (params.get("test_project_ids") or [])]

        if not (train_batch_ids or train_project_ids) or not (test_batch_ids or test_project_ids):
            raise ValueError("Explicit split requires selecting both training and held-out test batches or projects.")
        if set(train_batch_ids) & set(test_batch_ids):
            raise ValueError("Training and testing task batches must not overlap in explicit split mode.")
        if set(train_project_ids) & set(test_project_ids):
            raise ValueError("Training and testing projects must not overlap in explicit split mode.")

        train_samples, train_avail = collect_samples_for_species(
            species=species,
            group=training_job.group,
            user=training_job.created_by,
            batch_ids=train_batch_ids or None,
            project_ids=train_project_ids or None,
            max_samples=max_samples,
            seed=seed,
        )
        test_samples, test_avail = collect_samples_for_species(
            species=species,
            group=training_job.group,
            user=training_job.created_by,
            batch_ids=test_batch_ids or None,
            project_ids=test_project_ids or None,
            max_samples=max_samples,
            seed=seed + 1,
        )
        split_res = split_samples(
            train_samples,
            split_mode="explicit_split",
            explicit_test_samples=test_samples,
            seed=seed,
        )
        return species, None, species.name, split_res, train_avail + test_avail

    selected_batch_ids = [int(x) for x in (params.get("selected_batch_ids") or [])] or None
    selected_project_ids = [int(x) for x in (params.get("selected_project_ids") or [])] or None
    samples, total_available = collect_samples_for_species(
        species=species,
        group=training_job.group,
        user=training_job.created_by,
        batch_ids=selected_batch_ids,
        project_ids=selected_project_ids,
        max_samples=max_samples,
        seed=seed,
    )
    split_res = split_samples(samples, split_mode=split_mode, seed=seed)
    return species, None, species.name, split_res, total_available


def run_cnn_training_job(training_job_id: int, species_id: int | None = None) -> dict:
    """Execute a 1D-CNN training or fine-tuning job end-to-end inside a Celery worker."""
    temp_dir = None
    train_ds = None
    model = None

    try:
        training_job = ClassifierTrainingJob.objects.select_related("task_batch__species", "created_by", "group").get(
            id=training_job_id
        )
        params = dict(training_job.parameters or {})

        with _acquire_cnn_training_lock(training_job):
            update_classification_run_status(
                training_job, "in_progress", message="Collecting labeled vocalizations...", progress=8.0
            )

            cnn_mode = (params.get("cnn_mode") or "scratch").strip().lower()
            architecture = (params.get("architecture") or "cnn_2layer").strip().lower()
            epochs = max(1, min(200, int(params.get("epochs", 30))))
            batch_size = max(4, min(128, int(params.get("batch_size", 16))))
            dropout = max(0.0, min(0.8, float(params.get("dropout", 0.0))))
            pad_quantile = normalize_pad_quantile(params.get("pad_quantile", DEFAULT_PAD_QUANTILE))
            normalize_per_call = bool(params.get("normalize_per_call", True))
            use_class_weights = bool(params.get("use_class_weights", True))
            freeze_backbone = bool(params.get("freeze_backbone", False))

            base_classifier = None
            base_keras_path = None
            fixed_sample_rate = None
            fixed_max_len = None

            if cnn_mode == "finetune":
                base_id = params.get("base_classifier_id")
                if not base_id:
                    raise ValueError("base_classifier_id is required when fine-tuning an existing CNN.")
                base_classifier = Classifier.objects.get(id=int(base_id))
                if not base_classifier.is_cnn:
                    raise ValueError(f"Classifier '{base_classifier.name}' is not a 1D-CNN model.")
                base_keras_path = resolve_model_file_path(base_classifier.model_file)
                base_sidecar = load_sidecar_metadata(base_keras_path)
                fixed_sample_rate = int(base_sidecar["target_sample_rate"])
                fixed_max_len = int(base_sidecar["max_len"])
                architecture = str(base_sidecar.get("architecture", "finetuned_cnn"))
                if "normalize_per_call" not in params:
                    normalize_per_call = bool(base_sidecar.get("normalize_per_call", True))

            species, source_task_batch, name_suffix, split_res, total_available = _collect_and_split(
                training_job=training_job,
                params=params,
                species_id=species_id,
            )

            # Determine target_sample_rate and max_len STRICTLY from training split (no test length leakage)
            valid_train, target_sr, max_len = scan_sample_metadata(
                split_res.train_samples,
                fixed_sample_rate=fixed_sample_rate,
                fixed_max_len=fixed_max_len,
                pad_quantile=pad_quantile,
            )
            valid_test, _, _ = scan_sample_metadata(
                split_res.test_samples,
                fixed_sample_rate=target_sr,
                fixed_max_len=max_len,
                pad_quantile=pad_quantile,
            )

            # Ordered class names across train (and any test labels also present in train)
            class_names = sorted({s.label for s in valid_train})
            if len(class_names) < 2:
                raise ValueError("At least 2 call types with readable audio are required in the training set.")

            label_to_idx = {lbl: idx for idx, lbl in enumerate(class_names)}
            # Filter any held-out test calls whose label doesn't exist in training classes
            valid_test = [s for s in valid_test if s.label in label_to_idx]
            num_classes = len(class_names)

            temp_hash = hashlib.md5(f"{training_job.id}_{time.time_ns()}".encode()).hexdigest()[:8]
            temp_dir = os.path.join(get_local_tmp(), f"training_cnn_{training_job.id}_{temp_hash}")
            os.makedirs(temp_dir, exist_ok=True)

            train_mm_path = os.path.join(temp_dir, "train_waveforms.dat")
            test_mm_path = os.path.join(temp_dir, "test_waveforms.dat")

            total_to_extract = len(valid_train) + len(valid_test)
            update_classification_run_status(
                training_job,
                "in_progress",
                message=f"Extracting and standardizing {total_to_extract} waveforms ({target_sr} Hz, {max_len} samples)...",
                progress=15.0,
            )

            def _train_extract_progress(done, total):
                pct = 15.0 + 30.0 * (done / max(1, total))
                update_classification_run_status(training_job, "in_progress", progress=round(pct, 1))

            write_samples_to_memmap(
                samples=valid_train,
                memmap_path=train_mm_path,
                target_sample_rate=target_sr,
                max_len=max_len,
                normalize_per_call=normalize_per_call,
                progress_callback=_train_extract_progress,
            )

            if valid_test:
                write_samples_to_memmap(
                    samples=valid_test,
                    memmap_path=test_mm_path,
                    target_sample_rate=target_sr,
                    max_len=max_len,
                    normalize_per_call=normalize_per_call,
                )

            update_classification_run_status(
                training_job, "in_progress", message="Building 1D-CNN model...", progress=55.0
            )

            y_train_int = np.asarray([label_to_idx[s.label] for s in valid_train], dtype=np.int64)
            y_test_int = np.asarray([label_to_idx[s.label] for s in valid_test], dtype=np.int64)

            class_weight = _compute_class_weights(y_train_int, num_classes) if use_class_weights else None

            train_ds = build_memmap_py_dataset(
                memmap_path=train_mm_path,
                n_samples=len(valid_train),
                max_len=max_len,
                labels_int=y_train_int,
                num_classes=num_classes,
                batch_size=batch_size,
                shuffle=True,
            )

            update_classification_run_status(
                training_job, "in_progress", message=f"Training 1D-CNN ({epochs} epochs)...", progress=60.0
            )

            history_losses: list[float] = []
            history_accs: list[float] = []

            if cnn_mode == "finetune":
                model, head_names = build_finetuned_model(
                    base_keras_path=base_keras_path,
                    num_classes=num_classes,
                    dropout=dropout,
                )
                if freeze_backbone or epochs == 1:
                    set_backbone_trainable(model, head_names, trainable=not freeze_backbone)
                    lr = 1e-3 if freeze_backbone else 3e-4
                    compile_cnn_model(model, learning_rate=lr)
                    hist = model.fit(
                        train_ds,
                        epochs=epochs,
                        class_weight=class_weight,
                        verbose=0,
                        callbacks=[_build_epoch_progress_callback(training_job, epochs, epoch_offset=0)],
                    )
                    history_losses.extend(hist.history.get("loss", []))
                    history_accs.extend(hist.history.get("accuracy", []))
                else:
                    warmup_epochs = min(3, max(1, epochs // 4))
                    unfrozen_epochs = epochs - warmup_epochs
                    set_backbone_trainable(model, head_names, trainable=False)
                    compile_cnn_model(model, learning_rate=1e-3)
                    hist_warm = model.fit(
                        train_ds,
                        epochs=warmup_epochs,
                        class_weight=class_weight,
                        verbose=0,
                        callbacks=[_build_epoch_progress_callback(training_job, epochs, epoch_offset=0)],
                    )
                    history_losses.extend(hist_warm.history.get("loss", []))
                    history_accs.extend(hist_warm.history.get("accuracy", []))

                    set_backbone_trainable(model, head_names, trainable=True)
                    compile_cnn_model(model, learning_rate=3e-4)
                    hist_full = model.fit(
                        train_ds,
                        epochs=unfrozen_epochs,
                        class_weight=class_weight,
                        verbose=0,
                        callbacks=[_build_epoch_progress_callback(training_job, epochs, epoch_offset=warmup_epochs)],
                    )
                    history_losses.extend(hist_full.history.get("loss", []))
                    history_accs.extend(hist_full.history.get("accuracy", []))
            else:
                model = build_cnn_model(
                    architecture=architecture,
                    max_len=max_len,
                    num_classes=num_classes,
                    dropout=dropout,
                    learning_rate=1e-3,
                )
                hist = model.fit(
                    train_ds,
                    epochs=epochs,
                    class_weight=class_weight,
                    verbose=0,
                    callbacks=[_build_epoch_progress_callback(training_job, epochs, epoch_offset=0)],
                )
                history_losses.extend(hist.history.get("loss", []))
                history_accs.extend(hist.history.get("accuracy", []))

            update_classification_run_status(
                training_job, "in_progress", message="Evaluating on held-out test set...", progress=92.0
            )

            if valid_test:
                test_probs = predict_memmap_probabilities(
                    model=model,
                    memmap_path=test_mm_path,
                    n_samples=len(valid_test),
                    max_len=max_len,
                    batch_size=min(64, max(8, batch_size * 2)),
                )
                eval_metrics = compute_evaluation_metrics(
                    y_pred_probs=test_probs,
                    y_true=y_test_int,
                    class_names=class_names,
                )
            else:
                eval_metrics = compute_evaluation_metrics(
                    y_pred_probs=np.zeros((0, num_classes), dtype=np.float32),
                    y_true=np.zeros((0,), dtype=np.int64),
                    class_names=class_names,
                )

            final_train_loss = round(float(history_losses[-1]), 4) if history_losses else None
            final_train_acc_pct = round(float(history_accs[-1]) * 100.0, 2) if history_accs else None

            metrics = {
                "algorithm_type": "cnn",
                "cnn_mode": cnn_mode,
                "architecture": architecture,
                "base_classifier_id": base_classifier.id if base_classifier else None,
                "base_classifier_name": base_classifier.name if base_classifier else None,
                "freeze_backbone": freeze_backbone if cnn_mode == "finetune" else False,
                "requested_split_mode": split_res.requested_mode,
                "effective_split_mode": split_res.effective_mode,
                "fallback_reason": split_res.fallback_reason,
                "total_available_samples": total_available,
                "train_count": len(valid_train),
                "test_count": len(valid_test),
                "train_recording_count": split_res.train_group_count,
                "test_recording_count": split_res.test_group_count,
                "target_sample_rate": target_sr,
                "max_len": max_len,
                "pad_quantile": pad_quantile,
                "normalize_per_call": normalize_per_call,
                "use_class_weights": use_class_weights,
                "dropout": dropout,
                "epochs": epochs,
                "batch_size": batch_size,
                "final_train_loss": final_train_loss,
                "final_train_accuracy_pct": final_train_acc_pct,
                **eval_metrics,
            }

            update_classification_run_status(
                training_job, "in_progress", message="Saving .keras model and metadata...", progress=96.0
            )

            identifier = str(source_task_batch.id) if source_task_batch else f"species_{species.id}"
            keras_path, keras_filename = _build_cnn_model_paths(identifier)
            model.save(keras_path)

            sidecar_data = {
                "schema_version": SIDECAR_SCHEMA_VERSION,
                "origin": "finetuned" if cnn_mode == "finetune" else "trained",
                "architecture": architecture,
                "target_sample_rate": target_sr,
                "max_len": max_len,
                "pad_quantile": pad_quantile,
                "normalize_per_call": normalize_per_call,
                "class_names": class_names,
                "species_id": species.id,
                "species_name": species.name,
                "base_classifier_id": base_classifier.id if base_classifier else None,
                "training_job_id": training_job.id,
            }
            save_sidecar_metadata(keras_path, sidecar_data)

            classifier_name = (training_job.name or "").strip() or f"1D-CNN Classifier: {name_suffix}"
            acc_summary = f"Test Accuracy: {metrics['test_accuracy_pct']:.1f}%"
            base_desc = (training_job.description or "").strip()
            full_description = (
                f"{base_desc} ({acc_summary})"
                if base_desc
                else (
                    f"1D-CNN ({architecture}) classifier trained on {len(valid_train)} calls "
                    f"and evaluated on {len(valid_test)} held-out calls. {acc_summary}."
                )
            )

            classifier = Classifier.objects.create(
                name=classifier_name,
                description=full_description,
                response_format="full_probability",
                celery_task=CNN_CLASSIFICATION_TASK,
                service_url="",
                endpoint="",
                source_task_batch=source_task_batch,
                base_classifier=base_classifier,
                model_file=os.path.join("media", "models", "classifiers", keras_filename),
                species=species,
                is_active=True,
                created_by=training_job.created_by,
                group=training_job.group,
            )

            training_job.classifier = classifier
            training_job.metrics = metrics
            training_job.status = "completed"
            training_job.progress = 100.0
            training_job.error_message = ""
            training_job.save(update_fields=["classifier", "metrics", "status", "progress", "error_message"])

            return {
                "status": "success",
                "message": (
                    f"Trained 1D-CNN classifier '{classifier.name}' on {len(valid_train)} calls "
                    f"(test accuracy: {metrics['test_accuracy_pct']:.1f}%)."
                ),
                "classifier_id": classifier.id,
                "model_path": keras_path,
                "accuracy": metrics["test_accuracy_pct"],
                "classes": class_names,
            }

    except Exception as exc:
        logger.exception("CNN training job %s failed: %s", training_job_id, exc)
        try:
            job = ClassifierTrainingJob.objects.get(id=training_job_id)
            update_classification_run_status(job, "failed", f"CNN training failed: {exc}")
        except Exception:
            pass
        return {"status": "error", "message": str(exc)}
    finally:
        if train_ds is not None:
            try:
                train_ds.close()
            except Exception:
                pass
        if model is not None:
            del model
        clear_keras_memory()
        cleanup_temp_dir(temp_dir)
