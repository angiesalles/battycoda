"""Celery task for running batched 1D-CNN waveform classification on recording segments.

IMPORTANT: Never import `keras` or `torch` at module top level. Celery's prefork
MainProcess imports this module during autodiscovery.
"""

import logging
import os

from celery import shared_task

from ..classification.result_processing import save_batch_results
from ..classification_utils import get_call_types, get_segments, update_classification_run_status
from . import CNN_CLASSIFICATION_TASK

logger = logging.getLogger(__name__)


@shared_task(bind=True, name=CNN_CLASSIFICATION_TASK)
def run_cnn_classification(self, classification_run_id: int) -> dict:
    """Classify all segments in a ClassificationRun using a `.keras` 1D-CNN classifier."""
    import numpy as np
    import soundfile as sf

    from battycoda_app.models.classification import ClassificationRun

    from .architectures import clear_keras_memory, configure_keras_runtime
    from .preprocessing import (
        extract_mono_from_soundfile,
        load_sidecar_metadata,
        resolve_model_file_path,
        standardize_waveform,
    )

    model = None

    try:
        classification_run = ClassificationRun.objects.select_related(
            "classifier__species",
            "label_scheme",
            "segmentation__recording__species",
        ).get(id=classification_run_id)

        update_classification_run_status(classification_run, "in_progress", progress=0.0)

        classifier = classification_run.classifier
        if not classifier:
            msg = "No classifier configured on this classification run."
            update_classification_run_status(classification_run, "failed", msg)
            return {"status": "error", "message": msg}

        recording = classification_run.segmentation.recording
        if not recording.wav_file or not os.path.exists(recording.wav_file.path):
            msg = f"WAV file not found for recording {recording.id}"
            update_classification_run_status(classification_run, "failed", msg)
            return {"status": "error", "message": msg}

        segments, seg_error = get_segments(
            recording,
            classification_run.segmentation,
            segment_filter=classification_run.segment_filter,
        )
        if not segments:
            update_classification_run_status(classification_run, "failed", seg_error)
            return {"status": "error", "message": seg_error}

        target_scheme = classification_run.effective_label_scheme
        calls, call_error = get_call_types(target_scheme)
        if not calls:
            update_classification_run_status(classification_run, "failed", call_error)
            return {"status": "error", "message": call_error}

        keras_path = resolve_model_file_path(classifier.model_file)
        if not os.path.exists(keras_path):
            msg = f"CNN model file not found: {keras_path}"
            update_classification_run_status(classification_run, "failed", msg)
            return {"status": "error", "message": msg}

        sidecar = load_sidecar_metadata(keras_path)
        target_sr = int(sidecar["target_sample_rate"])
        max_len = int(sidecar["max_len"])
        normalize_per_call = bool(sidecar.get("normalize_per_call", True))
        class_names = list(sidecar["class_names"])

        keras, torch = configure_keras_runtime()
        model = keras.saving.load_model(keras_path, compile=False, safe_mode=True)

        segment_list = list(segments.order_by("onset"))
        total_segments = len(segment_list)
        batch_size = 64
        num_batches = (total_segments + batch_size - 1) // batch_size

        with sf.SoundFile(recording.wav_file.path) as sf_handle:
            src_sr = int(sf_handle.samplerate)

            for batch_idx in range(num_batches):
                start = batch_idx * batch_size
                end = min(start + batch_size, total_segments)
                batch_segments = segment_list[start:end]

                batch_x = np.zeros((len(batch_segments), max_len, 1), dtype=np.float32)
                for row_i, seg in enumerate(batch_segments):
                    mono = extract_mono_from_soundfile(sf_handle, float(seg.onset), float(seg.offset))
                    batch_x[row_i, :, 0] = standardize_waveform(
                        mono_wave=mono,
                        source_sample_rate=src_sr,
                        target_sample_rate=target_sr,
                        max_len=max_len,
                        normalize_per_call=normalize_per_call,
                    )

                with torch.no_grad():
                    raw_out = model(batch_x, training=False)
                    probs = np.asarray(keras.ops.convert_to_numpy(raw_out), dtype=np.float32)

                # `save_batch_results` expects percentage values on [0, 100] and divides by 100.0
                batch_results = []
                for row_i, seg in enumerate(batch_segments):
                    prob_row = probs[row_i]
                    if classifier.response_format == "highest_only":
                        best_idx = int(np.argmax(prob_row))
                        class_probs_pct = {
                            name: (float(prob_row[idx]) * 100.0 if idx == best_idx else 0.0)
                            for idx, name in enumerate(class_names)
                        }
                    else:
                        class_probs_pct = {name: float(prob_row[idx]) * 100.0 for idx, name in enumerate(class_names)}
                    batch_results.append((seg.id, {"class_probabilities": class_probs_pct}, {"segment_id": seg.id}))

                save_batch_results(batch_results, classification_run, segments, calls)
                pct = round(100.0 * (end / max(1, total_segments)), 1)
                update_classification_run_status(classification_run, "in_progress", progress=pct)

        classification_run.status = "completed"
        classification_run.progress = 100.0
        classification_run.error_message = ""
        classification_run.save(update_fields=["status", "progress", "error_message"])

        return {
            "status": "success",
            "message": f"Successfully classified {total_segments} segments using 1D-CNN: {classifier.name}",
            "classification_run_id": classification_run.id,
        }

    except Exception as exc:
        logger.exception("CNN classification run %s failed: %s", classification_run_id, exc)
        try:
            run = ClassificationRun.objects.get(id=classification_run_id)
            update_classification_run_status(run, "failed", str(exc))
        except Exception:
            pass
        return {"status": "error", "message": str(exc)}
    finally:
        if model is not None:
            del model
        clear_keras_memory()
