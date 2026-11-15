"""Comprehensive unit and integration tests for BattyCoda 1D-CNN Classifier (v1)."""

import io
import os
import shutil
import subprocess
import sys
import tempfile

import numpy as np
import soundfile as sf
from django.contrib.auth.models import User
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import override_settings
from django.urls import reverse

from battycoda_app.audio.task_modules.cnn.architectures import (
    build_cnn_model,
    build_finetuned_model,
    clear_keras_memory,
    configure_keras_runtime,
    inspect_keras_model_file,
)
from battycoda_app.audio.task_modules.cnn.evaluation import (
    compute_evaluation_metrics,
    format_confusion_matrix_csv,
)
from battycoda_app.audio.task_modules.cnn.preprocessing import (
    WaveformSampleRef,
    build_memmap_py_dataset,
    load_sidecar_metadata,
    resolve_model_file_path,
    scan_sample_metadata,
    standardize_waveform,
    write_samples_to_memmap,
)
from battycoda_app.audio.task_modules.cnn.splitting import split_samples
from battycoda_app.audio.task_modules.queue_processor import process_classification_queue
from battycoda_app.models import (
    Call,
    ClassificationRun,
    Classifier,
    ClassifierTrainingJob,
    Group,
    GroupMembership,
    Project,
    Recording,
    Segment,
    Segmentation,
    SegmentationAlgorithm,
    Species,
    Task,
    TaskBatch,
)
from battycoda_app.models.classification import CallProbability, ClassificationResult
from battycoda_app.tests.test_base import BattycodaTestCase


def _write_synthetic_wav(path: str, sample_rate: int = 32000, duration_s: float = 1.2, stereo: bool = False):
    """Write a synthetic multi-tone WAV file with distinct call frequencies across segments."""
    n = int(sample_rate * duration_s)
    t = np.arange(n, dtype=np.float32) / float(sample_rate)
    # Mix of tones across time so slices have distinct spectral/temporal shapes
    wave = 0.4 * np.sin(2.0 * np.pi * 2500.0 * t) + 0.25 * np.cos(2.0 * np.pi * 7200.0 * t * (1.0 + 0.5 * t))
    if stereo:
        wave = np.stack([wave, 0.1 * wave], axis=1)
    sf.write(path, wave.astype(np.float32), samplerate=sample_rate)


def _build_raven_concatenate_keras_bytes(max_len: int = 640, num_classes: int = 3) -> bytes:
    """Create a `.keras` model matching Raven's R `layer_concatenate(list(wave_branch))` topology."""
    keras, _ = configure_keras_runtime()
    try:
        wave_input = keras.Input(shape=(max_len, 1), name="wave_input")
        x = keras.layers.Conv1D(8, 16, activation="gelu")(wave_input)
        x = keras.layers.MaxPooling1D(8)(x)
        x = keras.layers.Conv1D(16, 32, activation="gelu")(x)
        x = keras.layers.MaxPooling1D(8)(x)
        wave_branch = keras.layers.GlobalMaxPooling1D()(x)
        combined = keras.layers.Concatenate()([wave_branch])
        dense = keras.layers.Dense(32, activation="gelu")(combined)
        out = keras.layers.Dense(num_classes, activation="softmax")(dense)
        model = keras.Model(inputs=wave_input, outputs=out, name="raven_r_cnn")

        with tempfile.NamedTemporaryFile(suffix=".keras", delete=False) as tmp:
            tmp_path = tmp.name
        try:
            model.save(tmp_path)
            with open(tmp_path, "rb") as handle:
                return handle.read()
        finally:
            if os.path.exists(tmp_path):
                os.remove(tmp_path)
    finally:
        clear_keras_memory()


class CeleryPreforkLazyImportTest(BattycodaTestCase):
    """Ensure Celery task autodiscovery never imports `torch` or `keras` in MainProcess."""

    def test_celery_autodiscovery_does_not_import_torch_or_keras(self):
        code = (
            "import sys, django; "
            "import config.celery; "
            "django.setup(); "
            "config.celery.app.loader.import_default_modules(); "
            "import battycoda_app.audio.task_modules.cnn.predictor; "
            "import battycoda_app.audio.task_modules.queue_processor; "
            "import battycoda_app.audio.task_modules.training_tasks; "
            "import battycoda_app.audio.task_modules.classification.run_classification; "
            "loaded = [m for m in ('torch', 'keras') if m in sys.modules]; "
            "assert not loaded, f'Eagerly imported in MainProcess: {loaded}'"
        )
        proc = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=False)
        self.assertEqual(proc.returncode, 0, msg=f"Subprocess failed:\n{proc.stderr}")


class CnnPreprocessingAndSplittingTests(BattycodaTestCase):
    """Unit tests for waveform standardization, resampling, memmap streaming, and splitting."""

    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="cnn_unit_")

    def tearDown(self):
        shutil.rmtree(self.tmpdir, ignore_errors=True)
        clear_keras_memory()

    def test_silent_waveform_zscore_produces_zeros_without_nan(self):
        silent = np.zeros(1000, dtype=np.float32)
        out = standardize_waveform(
            mono_wave=silent,
            source_sample_rate=50000,
            target_sample_rate=50000,
            max_len=1024,
            normalize_per_call=True,
        )
        self.assertEqual(out.shape, (1024,))
        self.assertTrue(np.all(np.isfinite(out)))
        self.assertTrue(np.allclose(out, 0.0))

    def test_resampling_and_stereo_memmap_streaming(self):
        wav_a = os.path.join(self.tmpdir, "stereo_64k.wav")
        wav_b = os.path.join(self.tmpdir, "mono_32k.wav")
        _write_synthetic_wav(wav_a, sample_rate=64000, duration_s=0.5, stereo=True)
        _write_synthetic_wav(wav_b, sample_rate=32000, duration_s=0.5, stereo=False)

        samples = [
            WaveformSampleRef(wav_path=wav_a, onset=0.05, offset=0.10, label="A", group_key="rec_1"),
            WaveformSampleRef(wav_path=wav_b, onset=0.05, offset=0.10, label="B", group_key="rec_2"),
            WaveformSampleRef(wav_path=wav_b, onset=0.15, offset=0.22, label="A", group_key="rec_2"),
        ]
        valid, target_sr, max_len = scan_sample_metadata(samples, pad_quantile=0.98)
        self.assertEqual(len(valid), 3)
        self.assertEqual(target_sr, 32000)
        self.assertGreaterEqual(max_len, 512)

        mm_path = os.path.join(self.tmpdir, "waves.dat")
        write_samples_to_memmap(valid, mm_path, target_sample_rate=target_sr, max_len=max_len, normalize_per_call=True)
        ds = build_memmap_py_dataset(
            memmap_path=mm_path,
            n_samples=3,
            max_len=max_len,
            labels_int=np.array([0, 1, 0]),
            num_classes=2,
            batch_size=2,
            shuffle=False,
        )
        try:
            self.assertEqual(len(ds), 2)
            xb, yb = ds[0]
            self.assertEqual(xb.shape, (2, max_len, 1))
            self.assertEqual(yb.shape, (2, 2))
            self.assertTrue(np.all(np.isfinite(xb)))
        finally:
            ds.close()

    def test_recording_grouped_split_has_zero_recording_leakage_and_single_rec_fallback(self):
        multi_rec_samples = []
        for rec_idx in range(1, 6):
            for i in range(6):
                lbl = "ADS" if i % 2 == 0 else "EC"
                multi_rec_samples.append(
                    WaveformSampleRef(
                        wav_path="/tmp/fake.wav",
                        onset=float(i) * 0.1,
                        offset=float(i + 1) * 0.1,
                        label=lbl,
                        group_key=f"recording_{rec_idx}",
                    )
                )

        res = split_samples(multi_rec_samples, split_mode="recording_grouped", seed=42)
        self.assertEqual(res.effective_mode, "recording_grouped")
        self.assertIsNone(res.fallback_reason)
        train_groups = {s.group_key for s in res.train_samples}
        test_groups = {s.group_key for s in res.test_samples}
        self.assertTrue(train_groups.isdisjoint(test_groups))
        self.assertEqual({s.label for s in res.train_samples}, {"ADS", "EC"})

        # Single recording must automatically fall back to stratified_random
        single_rec_samples = [
            WaveformSampleRef(
                wav_path="/tmp/one.wav",
                onset=float(i) * 0.1,
                offset=float(i + 1) * 0.1,
                label="ADS" if i < 5 else "EC",
                group_key="recording_only",
            )
            for i in range(10)
        ]
        fallback_res = split_samples(single_rec_samples, split_mode="recording_grouped", seed=42)
        self.assertEqual(fallback_res.effective_mode, "stratified_random")
        self.assertIsNotNone(fallback_res.fallback_reason)
        self.assertGreater(len(fallback_res.test_samples), 0)


class CnnArchitecturesAndEvaluationTests(BattycodaTestCase):
    """Tests for presets, short-call pooling safety, R Concatenate models, and metrics."""

    def tearDown(self):
        clear_keras_memory()

    def test_both_presets_handle_short_waveforms(self):
        keras, torch = configure_keras_runtime()
        for preset in ("cnn_2layer", "cnn_3layer_gru"):
            model = build_cnn_model(architecture=preset, max_len=128, num_classes=3, dropout=0.2)
            x = np.random.randn(4, 128, 1).astype(np.float32)
            with torch.no_grad():
                probs = keras.ops.convert_to_numpy(model(x, training=False))
            self.assertEqual(probs.shape, (4, 3))
            self.assertTrue(np.allclose(np.sum(probs, axis=1), 1.0, atol=1e-4))
            clear_keras_memory()

    def test_raven_concatenate_model_inspection_and_finetune_reheading(self):
        keras_bytes = _build_raven_concatenate_keras_bytes(max_len=640, num_classes=3)
        with tempfile.NamedTemporaryFile(suffix=".keras", delete=False) as tmp:
            tmp.write(keras_bytes)
            tmp_path = tmp.name

        try:
            meta = inspect_keras_model_file(tmp_path)
            self.assertEqual(meta["max_len"], 640)
            self.assertEqual(meta["num_classes"], 3)

            reheaded, head_names = build_finetuned_model(tmp_path, num_classes=4, dropout=0.25)
            self.assertEqual(len(head_names), 2)
            keras, torch = configure_keras_runtime()
            x = np.random.randn(2, 640, 1).astype(np.float32)
            with torch.no_grad():
                probs = keras.ops.convert_to_numpy(reheaded(x, training=False))
            self.assertEqual(probs.shape, (2, 4))
            self.assertTrue(np.allclose(np.sum(probs, axis=1), 1.0, atol=1e-4))
        finally:
            if os.path.exists(tmp_path):
                os.remove(tmp_path)

    def test_evaluation_metrics_and_csv_orientation(self):
        probs = np.array(
            [
                [0.85, 0.10, 0.05],
                [0.20, 0.60, 0.20],
                [0.45, 0.40, 0.15],
                [0.05, 0.15, 0.80],
            ],
            dtype=np.float32,
        )
        y_true = np.array([0, 1, 1, 2], dtype=np.int64)
        metrics = compute_evaluation_metrics(probs, y_true, ["ADS", "DC", "EC"])
        self.assertAlmostEqual(metrics["test_accuracy_pct"], 75.0)
        self.assertAlmostEqual(metrics["top2_accuracy_pct"], 100.0)
        self.assertTrue(metrics["show_top2"])
        # Row 0 (Predicted ADS) should have 1 actual ADS (col 0) and 1 actual DC (col 1)
        cm = metrics["confusion_matrix"]
        self.assertEqual(cm["matrix"][0], [1, 1, 0])
        csv_text = format_confusion_matrix_csv(cm)
        lines = [line.strip() for line in csv_text.strip().splitlines()]
        self.assertEqual(lines[0], "Prediction,ADS,DC,EC")
        self.assertEqual(lines[1], "ADS,1,1,0")


@override_settings(
    CELERY_TASK_ALWAYS_EAGER=True,
    CELERY_TASK_EAGER_PROPAGATES=True,
)
class CnnEndToEndWorkflowTests(BattycodaTestCase):
    """Integration tests covering views, Celery training, upload, fine-tuning, and queued inference."""

    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="cnn_e2e_media_")
        self._media_override = override_settings(MEDIA_ROOT=self.tmpdir)
        self._media_override.enable()

        self.user = User.objects.create_user(username="cnnuser", email="cnn@example.com", password="password123")
        self.group = Group.objects.create(name="Bat Lab", description="Research group")
        GroupMembership.objects.create(user=self.user, group=self.group, is_admin=True)
        self.profile = self.user.profile
        self.profile.group = self.group
        self.profile.save()
        self.client.login(username="cnnuser", password="password123")

        self.species = Species.objects.create(
            name="Carollia perspicillata",
            description="Short-tailed fruit bat",
            created_by=self.user,
            group=self.group,
        )
        self.call_ads = Call.objects.create(species=self.species, short_name="ADS", long_name="Aggressive Down-Sweep")
        self.call_dc = Call.objects.create(species=self.species, short_name="DC", long_name="Distress Call")
        self.call_ec = Call.objects.create(species=self.species, short_name="EC", long_name="Echolocation Call")

        self.project = Project.objects.create(
            name="Colony Cage",
            description="Cage recordings",
            created_by=self.user,
            group=self.group,
        )

        # Create two synthetic WAV recordings & TaskBatches with labeled calls
        os.makedirs(os.path.join(self.tmpdir, "task_batches"), exist_ok=True)
        self.wav1_rel = "task_batches/rec1.wav"
        self.wav2_rel = "task_batches/rec2.wav"
        self.wav1_abs = os.path.join(self.tmpdir, self.wav1_rel)
        self.wav2_abs = os.path.join(self.tmpdir, self.wav2_rel)
        _write_synthetic_wav(self.wav1_abs, sample_rate=32000, duration_s=1.5)
        _write_synthetic_wav(self.wav2_abs, sample_rate=32000, duration_s=1.5)

        self.batch1 = TaskBatch.objects.create(
            name="Colony Batch 1",
            created_by=self.user,
            wav_file_name="rec1.wav",
            wav_file=self.wav1_rel,
            species=self.species,
            project=self.project,
            group=self.group,
        )
        self.batch2 = TaskBatch.objects.create(
            name="Experiment Batch 2",
            created_by=self.user,
            wav_file_name="rec2.wav",
            wav_file=self.wav2_rel,
            species=self.species,
            project=self.project,
            group=self.group,
        )

        labels = ["ADS", "DC", "EC"]
        for b_idx, batch in enumerate((self.batch1, self.batch2)):
            for i in range(9):
                onset = round(0.05 + i * 0.12, 3)
                offset = round(onset + 0.08, 3)
                Task.objects.create(
                    wav_file_name=f"rec{b_idx + 1}.wav",
                    onset=onset,
                    offset=offset,
                    species=self.species,
                    project=self.project,
                    batch=batch,
                    created_by=self.user,
                    group=self.group,
                    status="done",
                    is_done=True,
                    label=labels[i % 3],
                )

    def tearDown(self):
        self._media_override.disable()
        shutil.rmtree(self.tmpdir, ignore_errors=True)
        clear_keras_memory()

    def test_scratch_training_finetuning_queued_inference_and_metrics_csv(self):
        # 1. Train 1D-CNN from Batch 1 via view POST
        create_url = reverse("battycoda_app:create_classifier_training_job")
        resp = self.client.post(
            create_url,
            {
                "batch_id": self.batch1.id,
                "name": "Carollia 2-Layer CNN",
                "description": "Unit test CNN",
                "algorithm_type": "cnn",
                "cnn_options_present": "1",
                "cnn_mode": "scratch",
                "architecture": "cnn_2layer",
                "split_mode": "recording_grouped",
                "normalize_per_call": "on",
                "use_class_weights": "on",
                "dropout": "0.1",
                "pad_quantile": "98",
                "epochs": "2",
                "batch_size": "8",
            },
        )
        self.assertEqual(resp.status_code, 302)

        job = ClassifierTrainingJob.objects.latest("id")
        self.assertEqual(job.status, "completed", msg=f"Job failed: {job.error_message}")
        self.assertIsNotNone(job.classifier)
        self.assertIsNotNone(job.metrics)
        self.assertEqual(job.metrics["effective_split_mode"], "stratified_random")  # single-batch fallback!
        self.assertIn("confusion_matrix", job.metrics)

        base_clf = job.classifier
        self.assertTrue(base_clf.is_cnn)
        self.assertEqual(base_clf.origin_label, "1D-CNN")
        self.assertEqual(base_clf.service_url, "")

        keras_path = resolve_model_file_path(base_clf.model_file)
        self.assertTrue(os.path.exists(keras_path))
        sidecar = load_sidecar_metadata(keras_path)
        self.assertEqual(sidecar["class_names"], ["ADS", "DC", "EC"])

        # 2. Render job detail page and download confusion matrix CSV
        detail_resp = self.client.get(reverse("battycoda_app:classifier_training_job_detail", args=[job.id]))
        self.assertEqual(detail_resp.status_code, 200)
        self.assertContains(detail_resp, "Evaluation Metrics")
        self.assertContains(detail_resp, "Download Confusion Matrix CSV")

        csv_resp = self.client.get(reverse("battycoda_app:download_confusion_matrix_csv", args=[job.id]))
        self.assertEqual(csv_resp.status_code, 200)
        self.assertEqual(csv_resp["Content-Type"], "text/csv")
        self.assertTrue(csv_resp.content.decode("utf-8").startswith("Prediction,ADS,DC,EC"))

        # 3. Fine-tune base_clf onto a DIFFERENT species with 2 call types using explicit split
        species2 = Species.objects.create(
            name="Rousettus aegyptiacus Test",
            created_by=self.user,
            group=self.group,
        )
        Call.objects.create(species=species2, short_name="Tr", long_name="Trill")
        Call.objects.create(species=species2, short_name="Ba", long_name="Bark")

        sp2_b1 = TaskBatch.objects.create(
            name="Rousettus Train Batch",
            created_by=self.user,
            wav_file_name="rec1.wav",
            wav_file=self.wav1_rel,
            species=species2,
            project=self.project,
            group=self.group,
        )
        sp2_b2 = TaskBatch.objects.create(
            name="Rousettus Test Batch",
            created_by=self.user,
            wav_file_name="rec2.wav",
            wav_file=self.wav2_rel,
            species=species2,
            project=self.project,
            group=self.group,
        )
        for batch in (sp2_b1, sp2_b2):
            for i in range(6):
                onset = round(0.1 + i * 0.15, 3)
                Task.objects.create(
                    wav_file_name="rec.wav",
                    onset=onset,
                    offset=round(onset + 0.08, 3),
                    species=species2,
                    project=self.project,
                    batch=batch,
                    created_by=self.user,
                    group=self.group,
                    status="done",
                    is_done=True,
                    label="Tr" if i % 2 == 0 else "Ba",
                )

        sp_url = reverse("battycoda_app:create_classifier_from_species", args=[species2.id])
        ft_resp = self.client.post(
            sp_url,
            {
                "name": "Fine-Tuned Rousettus CNN",
                "algorithm_type": "cnn",
                "cnn_options_present": "1",
                "cnn_mode": "finetune",
                "base_classifier_id": str(base_clf.id),
                "split_mode": "explicit_split",
                "train_batch_ids": [str(sp2_b1.id)],
                "test_batch_ids": [str(sp2_b2.id)],
                "normalize_per_call": "on",
                "use_class_weights": "on",
                "dropout": "0.1",
                "epochs": "4",
                "batch_size": "4",
            },
        )
        self.assertEqual(ft_resp.status_code, 302)
        ft_job = ClassifierTrainingJob.objects.latest("id")
        self.assertEqual(ft_job.status, "completed", msg=f"Fine-tune job failed: {ft_job.error_message}")
        ft_clf = ft_job.classifier
        self.assertEqual(ft_clf.base_classifier_id, base_clf.id)
        self.assertEqual(ft_clf.origin_label, "Fine-Tuned CNN")
        self.assertEqual(ft_job.metrics["effective_split_mode"], "explicit_split")

        # 4. Run queued ClassificationRun on a Recording segmentation (ensuring empty service_url routes to CNN, not Dummy!)
        recording = Recording.all_objects.create(
            name="Inference Recording",
            wav_file=self.wav1_rel,
            species=self.species,
            project=self.project,
            group=self.group,
            created_by=self.user,
        )
        algo = SegmentationAlgorithm.objects.create(name="Thresh", algorithm_type="threshold")
        seg_run = Segmentation.objects.create(
            recording=recording,
            name="Seg 1",
            created_by=self.user,
            algorithm=algo,
            status="completed",
        )
        s1 = Segment.objects.create(
            segmentation=seg_run, recording=recording, onset=0.10, offset=0.20, created_by=self.user
        )
        s2 = Segment.objects.create(
            segmentation=seg_run, recording=recording, onset=0.35, offset=0.48, created_by=self.user
        )

        cls_run = ClassificationRun.objects.create(
            name="CNN Inference Run",
            segmentation=seg_run,
            created_by=self.user,
            group=self.group,
            algorithm_type="full_probability",
            classifier=base_clf,
            status="queued",
        )

        q_res = process_classification_queue()
        self.assertEqual(q_res["status"], "success")

        cls_run.refresh_from_db()
        self.assertEqual(cls_run.status, "completed", msg=f"Inference failed: {cls_run.error_message}")
        self.assertEqual(ClassificationResult.objects.filter(classification_run=cls_run).count(), 2)

        for seg in (s1, s2):
            res_obj = ClassificationResult.objects.get(classification_run=cls_run, segment=seg)
            probs = list(
                CallProbability.objects.filter(classification_result=res_obj).values_list("probability", flat=True)
            )
            self.assertEqual(len(probs), 3)
            self.assertAlmostEqual(sum(probs), 1.0, places=2)

    def test_upload_external_raven_keras_classifier_view(self):
        keras_bytes = _build_raven_concatenate_keras_bytes(max_len=640, num_classes=3)
        upload_url = reverse("battycoda_app:upload_cnn_classifier")

        # Wrong class count should fail cleanly and redirect back
        bad_file = SimpleUploadedFile(
            "carollia_r.keras", io.BytesIO(keras_bytes).getvalue(), content_type="application/octet-stream"
        )
        bad_resp = self.client.post(
            upload_url,
            {
                "name": "Bad Upload",
                "species_id": str(self.species.id),
                "target_sample_rate": "250000",
                "class_names": "ADS, DC",  # Only 2 instead of 3
                "normalize_per_call": "on",
                "keras_file": bad_file,
            },
        )
        self.assertEqual(bad_resp.status_code, 302)
        self.assertFalse(Classifier.objects.filter(name="Bad Upload").exists())

        # Valid 3-class upload succeeds
        good_file = SimpleUploadedFile(
            "carollia_r.keras", io.BytesIO(keras_bytes).getvalue(), content_type="application/octet-stream"
        )
        good_resp = self.client.post(
            upload_url,
            {
                "name": "Uploaded R Carollia CNN",
                "species_id": str(self.species.id),
                "target_sample_rate": "250000",
                "class_names": "ADS, DC, EC",
                "normalize_per_call": "on",
                "keras_file": good_file,
            },
        )
        self.assertEqual(good_resp.status_code, 302)
        uploaded_clf = Classifier.objects.get(name="Uploaded R Carollia CNN")
        self.assertTrue(uploaded_clf.is_cnn)
        self.assertEqual(uploaded_clf.origin_label, "Uploaded CNN")
        sidecar = load_sidecar_metadata(resolve_model_file_path(uploaded_clf.model_file))
        self.assertEqual(sidecar["max_len"], 640)
        self.assertEqual(sidecar["target_sample_rate"], 250000)
        self.assertEqual(sidecar["class_names"], ["ADS", "DC", "EC"])
