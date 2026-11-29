"""Comprehensive tests for Flexible Label Schemes, Unknown/Multi-Species Uploads, Multi-Axis & Cascaded Classification, Explicit Apply Results, and Wide Segment CSV Exports."""

import csv
import importlib
import io
import math
import os
import secrets
import struct
import tempfile
import wave

from django.apps import apps
from django.contrib.auth.models import User
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import Client, override_settings
from django.urls import reverse

from battycoda_app.audio.task_modules.classification.dummy_classifier import run_dummy_classifier
from battycoda_app.audio.task_modules.clustering.feature_extraction import get_project_segments_features
from battycoda_app.models import (
    CallProbability,
    ClassificationResult,
    ClassificationRun,
    Classifier,
    Group,
    GroupMembership,
    Label,
    LabelScheme,
    Project,
    Recording,
    Segment,
    Segmentation,
    SegmentationAlgorithm,
    SegmentLabel,
    Species,
    Task,
    UserProfile,
    upsert_segment_label,
)
from battycoda_app.models.clustering import (
    Cluster,
    ClusterCallMapping,
    ClusteringAlgorithm,
    ClusteringRun,
    SegmentCluster,
)
from battycoda_app.tests.test_base import BattycodaTestCase
from battycoda_app.views_classification.task_creation.helpers import create_task_batch_helper


def _make_sine_wav_bytes(duration_s: float = 0.5, sample_rate: int = 22050, freq_hz: float = 4000.0) -> bytes:
    buf = io.BytesIO()
    n_samples = int(duration_s * sample_rate)
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        frames = bytearray()
        for i in range(n_samples):
            val = int(12000 * math.sin(2.0 * math.pi * freq_hz * (i / sample_rate)))
            frames += struct.pack("<h", val)
        wf.writeframes(bytes(frames))
    return buf.getvalue()


class FlexibleLabelSchemesArchitectureTests(BattycodaTestCase):
    """End-to-end verification of LabelScheme/Label, multi-axis & cascaded runs, SegmentLabel, exports, and API."""

    def setUp(self):
        self.client = Client()
        self.user = User.objects.create_user(username="angie", email="angie@example.com", password="password123")
        self.group = Group.objects.create(name="Bat Lab", description="Bioacoustics Group")
        GroupMembership.objects.create(user=self.user, group=self.group, is_admin=True)
        self.profile = UserProfile.objects.get(user=self.user)
        self.profile.group = self.group
        self.profile.management_features_enabled = True
        self.api_key = secrets.token_urlsafe(24)
        self.profile.api_key = self.api_key
        self.profile.save()

        self.project = Project.objects.create(name="Belize Survey", group=self.group, created_by=self.user)
        self.seg_alg = SegmentationAlgorithm.objects.create(
            name="Threshold",
            algorithm_type="threshold",
            celery_task="battycoda_app.audio.task_modules.segmentation_tasks.auto_segment_recording_task",
        )

        # Scheme 1: Carollia Call Repertoire (call_type)
        self.carollia_scheme = LabelScheme.objects.create(
            name="Carollia Call Repertoire",
            dimension="call_type",
            axis_label="Call Type",
            subject_taxon="Carollia perspicillata",
            group=self.group,
            created_by=self.user,
        )
        self.call_ec = Label.objects.create(species=self.carollia_scheme, short_name="EC", display_order=1)
        self.call_dc = Label.objects.create(species=self.carollia_scheme, short_name="DC", display_order=2)

        # Scheme 2: Belize Bat Species ID (species, linked to Carollia Call Repertoire!)
        self.species_id_scheme = LabelScheme.objects.create(
            name="Belize Bat Species",
            dimension="species",
            axis_label="Bat Species",
            group=self.group,
            created_by=self.user,
        )
        self.lbl_carollia = Label.objects.create(
            species=self.species_id_scheme,
            short_name="Carollia perspicillata",
            linked_scheme=self.carollia_scheme,
            display_order=1,
        )
        self.lbl_pteronotus = Label.objects.create(
            species=self.species_id_scheme,
            short_name="Pteronotus fulvus",
            display_order=2,
        )

        # Scheme 3: Caller Sex (sex)
        self.sex_scheme = LabelScheme.objects.create(
            name="Caller Sex",
            dimension="sex",
            axis_label="Sex",
            group=self.group,
            created_by=self.user,
        )
        self.lbl_female = Label.objects.create(species=self.sex_scheme, short_name="Female", display_order=1)
        self.lbl_male = Label.objects.create(species=self.sex_scheme, short_name="Male", display_order=2)

        # Classifiers for each scheme
        self.species_clf = Classifier.objects.create(
            name="Belize Species Classifier",
            response_format="full_probability",
            species=self.species_id_scheme,
            is_active=True,
            group=self.group,
            created_by=self.user,
        )
        self.carollia_clf = Classifier.objects.create(
            name="Carollia Call Classifier",
            response_format="full_probability",
            species=self.carollia_scheme,
            expected_taxon="Carollia perspicillata",
            is_active=True,
            group=self.group,
            created_by=self.user,
        )
        self.sex_clf = Classifier.objects.create(
            name="Caller Sex Classifier",
            response_format="full_probability",
            species=self.sex_scheme,
            is_active=True,
            group=self.group,
            created_by=self.user,
        )

        self.client.login(username="angie", password="password123")

    def _create_segmented_recording(self, species=None, name="Field Rec 1"):
        wav_bytes = _make_sine_wav_bytes()
        rec = Recording.objects.create(
            name=name,
            wav_file=SimpleUploadedFile("field.wav", wav_bytes, content_type="audio/wav"),
            species=species,
            project=self.project,
            group=self.group,
            created_by=self.user,
            file_ready=True,
            processing_status="ready",
        )
        seg_run = Segmentation.objects.create(
            recording=rec,
            name="Auto Seg",
            algorithm=self.seg_alg,
            status="completed",
            created_by=self.user,
        )
        s1 = Segment.objects.create(
            recording=rec, segmentation=seg_run, name="S1", onset=0.05, offset=0.15, created_by=self.user
        )
        s2 = Segment.objects.create(
            recording=rec, segmentation=seg_run, name="S2", onset=0.20, offset=0.30, created_by=self.user
        )
        s3 = Segment.objects.create(
            recording=rec, segmentation=seg_run, name="S3", onset=0.32, offset=0.42, created_by=self.user
        )
        return rec, seg_run, [s1, s2, s3]

    def test_unknown_species_upload_via_simple_api_and_web(self):
        """Uploading a WAV without species_id succeeds and sets recording_scope='unknown_or_mixed'."""
        wav_file = SimpleUploadedFile("transect.wav", _make_sine_wav_bytes(), content_type="audio/wav")
        upload_url = reverse("battycoda_app:simple_api:upload_recording") + f"?api_key={self.api_key}"
        resp = self.client.post(
            upload_url,
            data={"name": "Night Transect 01", "project_id": self.project.id, "wav_file": wav_file},
        )
        self.assertEqual(resp.status_code, 200, resp.content)
        payload = resp.json()
        self.assertTrue(payload["success"])
        self.assertIsNone(payload["recording"]["species_id"])
        self.assertIsNone(payload["recording"]["species_name"])
        self.assertEqual(payload["recording"]["recording_scope"], "unknown_or_mixed")

        rec = Recording.objects.get(id=payload["recording"]["id"])
        self.assertEqual(rec.species_display, "Unknown / Mixed")

        # Listing recordings via Simple API and Web handles species=None cleanly
        list_resp = self.client.get(reverse("battycoda_app:simple_api:recordings_list") + f"?api_key={self.api_key}")
        self.assertEqual(list_resp.status_code, 200)
        self.assertEqual(list_resp.json()["count"], 1)

        web_list = self.client.get(reverse("battycoda_app:recording_list"))
        self.assertEqual(web_list.status_code, 200)
        self.assertContains(web_list, "Unknown / Mixed")

    def test_cascaded_species_to_call_type_and_explicit_apply_results(self):
        """Unknown recording -> Species ID run -> explicit Apply Results -> cascaded Call-Type run on Carollia subset."""
        rec, seg_run, (s1, s2, s3) = self._create_segmented_recording(species=None)

        # 1. Run Species ID classifier on unknown-species recording
        run1 = ClassificationRun.objects.create(
            name="Species Pass",
            segmentation=seg_run,
            created_by=self.user,
            group=self.group,
            algorithm_type="full_probability",
            classifier=self.species_clf,
            status="completed",
            progress=100.0,
        )
        self.assertEqual(run1.effective_label_scheme, self.species_id_scheme)

        # Populate realistic species probabilities:
        # s1 = Carollia (0.92), s2 = Pteronotus (0.88), s3 = Carollia low-conf (0.55)
        for seg, p_car, p_pte in [(s1, 0.92, 0.08), (s2, 0.12, 0.88), (s3, 0.55, 0.45)]:
            res = ClassificationResult.objects.create(classification_run=run1, segment=seg)
            CallProbability.objects.create(classification_result=res, call=self.lbl_carollia, probability=p_car)
            CallProbability.objects.create(classification_result=res, call=self.lbl_pteronotus, probability=p_pte)

        # Before explicit Apply Results, SegmentLabel is empty!
        self.assertEqual(SegmentLabel.objects.count(), 0)

        # 2. Explicitly Apply Results at threshold=0.70 via Simple API
        apply_url = (
            reverse("battycoda_app:simple_api:apply_classification_results", kwargs={"run_id": run1.id})
            + f"?api_key={self.api_key}"
        )
        apply_resp = self.client.post(apply_url, data={"threshold": "0.70"})
        self.assertEqual(apply_resp.status_code, 200)
        apply_data = apply_resp.json()
        self.assertEqual(apply_data["applied_count"], 2)  # s1 and s2 >= 0.70
        self.assertEqual(apply_data["skipped_low_confidence"], 1)  # s3 < 0.70

        self.assertEqual(
            SegmentLabel.objects.get(segment=s1, scheme=self.species_id_scheme).label_text,
            "Carollia perspicillata",
        )
        self.assertEqual(
            SegmentLabel.objects.get(segment=s2, scheme=self.species_id_scheme).label_text,
            "Pteronotus fulvus",
        )

        # 3. Launch Cascaded Call-Type Run filtered ONLY to 'Carollia perspicillata' segments!
        run2 = ClassificationRun.objects.create(
            name="Cascaded Carollia Call Types",
            segmentation=seg_run,
            created_by=self.user,
            group=self.group,
            algorithm_type="full_probability",
            classifier=self.carollia_clf,
            segment_filter={
                "filter_scheme_id": self.species_id_scheme.id,
                "include_labels": ["Carollia perspicillata"],
            },
            status="queued",
        )
        out = run_dummy_classifier(run2.id)
        self.assertEqual(out["status"], "success")

        # Only s1 (the confirmed Carollia segment!) should have a ClassificationResult in run2!
        run2_results = list(ClassificationResult.objects.filter(classification_run=run2))
        self.assertEqual(len(run2_results), 1)
        self.assertEqual(run2_results[0].segment_id, s1.id)
        # And probabilities are stored against Carollia Call Repertoire (EC, DC)
        prob_calls = set(run2_results[0].probabilities.values_list("call__short_name", flat=True))
        self.assertEqual(prob_calls, {"EC", "DC"})

    def test_multi_axis_batches_human_priority_and_wide_csv_export(self):
        """Same segments can have Call-Type AND Sex TaskBatches; human annotations beat ML; Wide CSV pivots all axes."""
        rec, seg_run, (s1, s2, _s3) = self._create_segmented_recording(species=self.carollia_scheme, name="Cage Rec")

        # Run A: Call Type
        run_calls = ClassificationRun.objects.create(
            name="Calls Run",
            segmentation=seg_run,
            created_by=self.user,
            group=self.group,
            algorithm_type="full_probability",
            classifier=self.carollia_clf,
            status="completed",
            progress=100.0,
        )
        for seg in (s1, s2):
            r = ClassificationResult.objects.create(classification_run=run_calls, segment=seg)
            CallProbability.objects.create(classification_result=r, call=self.call_ec, probability=0.80)
            CallProbability.objects.create(classification_result=r, call=self.call_dc, probability=0.20)

        # Run B: Caller Sex on the EXACT SAME segmentation!
        run_sex = ClassificationRun.objects.create(
            name="Sex Run",
            segmentation=seg_run,
            created_by=self.user,
            group=self.group,
            algorithm_type="full_probability",
            classifier=self.sex_clf,
            status="completed",
            progress=100.0,
        )
        for seg, pf, pm in [(s1, 0.91, 0.09), (s2, 0.25, 0.75)]:
            r = ClassificationResult.objects.create(classification_run=run_sex, segment=seg)
            CallProbability.objects.create(classification_result=r, call=self.lbl_female, probability=pf)
            CallProbability.objects.create(classification_result=r, call=self.lbl_male, probability=pm)

        # Create TaskBatch 1 (Call Type) and TaskBatch 2 (Sex) on the same segments!
        batch_calls, cnt_calls, _ = create_task_batch_helper(run_calls, "Review Calls", "", self.user, self.group)
        batch_sex, cnt_sex, _ = create_task_batch_helper(run_sex, "Review Sex", "", self.user, self.group)
        self.assertEqual(cnt_calls, 2)
        self.assertEqual(cnt_sex, 2)
        self.assertEqual(batch_calls.species, self.carollia_scheme)
        self.assertEqual(batch_sex.species, self.sex_scheme)

        # Human completes s1 Call Type task as "DC" -> automatically writes SegmentLabel(provenance='human_task')
        t_call_s1 = Task.objects.get(batch=batch_calls, source_segment=s1)
        t_call_s1.label = "DC"
        t_call_s1.status = "done"
        t_call_s1.annotated_by = self.user
        t_call_s1.save()

        sl_call = SegmentLabel.objects.get(segment=s1, scheme=self.carollia_scheme)
        self.assertEqual(sl_call.label_text, "DC")
        self.assertEqual(sl_call.provenance, "human_task")

        # Attempting automated Apply Results on run_calls MUST NOT overwrite human annotation "DC" with "EC"!
        _, updated = upsert_segment_label(
            segment_id=s1.id,
            scheme_id=self.carollia_scheme.id,
            label_text="EC",
            confidence=0.80,
            provenance="auto_accepted",
        )
        self.assertFalse(updated)
        sl_call.refresh_from_db()
        self.assertEqual(sl_call.label_text, "DC")

        # Explicitly apply Sex predictions
        self.client.post(
            reverse("battycoda_app:apply_classification_results", kwargs={"run_id": run_sex.id}),
            data={"threshold": "0.70"},
        )

        # Export Wide Multi-Axis Segment CSV for the project
        export_resp = self.client.get(
            reverse("battycoda_app:export_project_segments_csv", kwargs={"project_id": self.project.id})
        )
        self.assertEqual(export_resp.status_code, 200)
        csv_text = b"".join(export_resp.streaming_content).decode("utf-8")
        rows = list(csv.DictReader(io.StringIO(csv_text)))
        self.assertEqual(len(rows), 3)

        row_s1 = next(r for r in rows if int(r["Segment ID"]) == s1.id)
        self.assertEqual(row_s1["Carollia Call Repertoire (Call Type) [Label]"], "DC")
        self.assertEqual(row_s1["Carollia Call Repertoire (Call Type) [Provenance]"], "human_task")
        self.assertEqual(row_s1["Caller Sex (Sex) [Label]"], "Female")
        self.assertEqual(row_s1["Caller Sex (Sex) [Provenance]"], "auto_accepted")

        # Simple API segment-labels endpoint returns both axes on s1
        sl_api_resp = self.client.get(
            reverse("battycoda_app:simple_api:recording_segment_labels", kwargs={"recording_id": rec.id})
            + f"?api_key={self.api_key}"
        )
        self.assertEqual(sl_api_resp.status_code, 200)
        s1_payload = next(x for x in sl_api_resp.json()["segments"] if x["id"] == s1.id)
        axes = {lbl["axis_label"]: lbl["label"] for lbl in s1_payload["labels"]}
        self.assertEqual(axes, {"Call Type": "DC", "Sex": "Female"})

    def test_unattributed_project_clustering_and_apply_cluster_mappings(self):
        """Project-wide feature extraction & cluster mapping application work when Recording.species is None."""
        unknown_project = Project.objects.create(name="Unknown Field Cave", group=self.group, created_by=self.user)
        wav_bytes = _make_sine_wav_bytes(duration_s=0.6)
        rel_wav_name = f"test_cave_{secrets.token_hex(8)}.wav"

        with tempfile.TemporaryDirectory() as tmpdir, override_settings(MEDIA_ROOT=tmpdir):
            tmp_wav_path = os.path.join(tmpdir, rel_wav_name)
            with open(tmp_wav_path, "wb") as tf:
                tf.write(wav_bytes)

            rec = Recording.objects.create(
                name="Cave Unknown",
                wav_file=SimpleUploadedFile("cave.wav", wav_bytes, content_type="audio/wav"),
                species=None,
                project=unknown_project,
                group=self.group,
                created_by=self.user,
                file_ready=True,
            )
            # Point wav_file at real temp WAV inside MEDIA_ROOT because test_settings mocks storage._save
            Recording.objects.filter(id=rec.id).update(wav_file=rel_wav_name)
            rec.refresh_from_db()

            seg_run = Segmentation.objects.create(
                recording=rec,
                name="Seg",
                algorithm=self.seg_alg,
                status="completed",
                created_by=self.user,
            )
            seg1 = Segment.objects.create(
                recording=rec, segmentation=seg_run, name="C1", onset=0.05, offset=0.25, created_by=self.user
            )
            seg2 = Segment.objects.create(
                recording=rec, segmentation=seg_run, name="C2", onset=0.30, offset=0.50, created_by=self.user
            )

            seg_ids, features, _meta, _skipped, failed = get_project_segments_features(
                unknown_project.id,
                species_id=None,
                feature_method="mfcc",
            )
            self.assertEqual(sorted(seg_ids), sorted([seg1.id, seg2.id]))
            self.assertEqual(features.shape[0], 2)
            self.assertEqual(len(failed), 0)

            # Create completed clustering run + cluster mapping to Belize Bat Species and apply!
            calg = ClusteringAlgorithm.objects.create(name="KMeans", algorithm_type="kmeans", created_by=self.user)
            crun = ClusteringRun.objects.create(
                name="Cave Clusters",
                scope="project",
                project=unknown_project,
                species=None,
                algorithm=calg,
                status="completed",
                created_by=self.user,
                group=self.group,
            )
            cluster = Cluster.objects.create(clustering_run=crun, cluster_id=0, size=2)
            SegmentCluster.objects.create(segment=seg1, cluster=cluster, confidence=0.9)
            SegmentCluster.objects.create(segment=seg2, cluster=cluster, confidence=0.8)
            ClusterCallMapping.objects.create(
                cluster=cluster,
                call=self.lbl_carollia,
                confidence=0.95,
                created_by=self.user,
            )

            resp = self.client.post(reverse("battycoda_app:apply_cluster_mappings", kwargs={"run_id": crun.id}))
            self.assertEqual(resp.status_code, 302)
            self.assertEqual(
                SegmentLabel.objects.filter(
                    scheme=self.species_id_scheme,
                    label_text="Carollia perspicillata",
                    provenance="cluster_mapping",
                ).count(),
                2,
            )

    def test_migration_0036_lossless_saccopteryx_and_rousettus_enrichment(self):
        """Migration 0036 promotes Saccopteryx to system, prunes ONLY empty clones, and tags Rousettus schemes."""
        mig = importlib.import_module("battycoda_app.migrations.0036_backfill_label_schemes_and_cleanup")

        r_sys = Species.objects.create(name="Rousettus aegyptiacus", is_system=True)
        r_beh = Species.objects.create(name="Rousettus-Call Level", group=self.group, created_by=self.user)
        g2 = Group.objects.create(name="Empty Signup Group")
        g3 = Group.objects.create(name="Active Sacc Group")
        sacc_empty = Species.objects.create(name="Saccopteryx bilineata", group=g2, created_by=self.user)
        sacc_used = Species.objects.create(name="Saccopteryx bilineata", group=g3, created_by=self.user)
        Recording.objects.create(
            name="Real Sacc Rec",
            wav_file="sacc.wav",
            species=sacc_used,
            project=self.project,
            group=g3,
            created_by=self.user,
        )

        mig.forwards_backfill(apps, None)

        r_sys.refresh_from_db()
        r_beh.refresh_from_db()
        self.assertEqual(r_sys.subject_taxon, "Rousettus aegyptiacus")
        self.assertEqual(r_sys.axis_label, "Syllable")
        self.assertEqual(r_beh.dimension, "behavior")
        self.assertEqual(r_beh.subject_taxon, "Rousettus aegyptiacus")

        # System Saccopteryx created; empty clone deleted; clone with recording preserved!
        self.assertTrue(Species.objects.filter(name="Saccopteryx bilineata", is_system=True).exists())
        self.assertFalse(Species.objects.filter(id=sacc_empty.id).exists())
        self.assertTrue(Species.objects.filter(id=sacc_used.id).exists())
