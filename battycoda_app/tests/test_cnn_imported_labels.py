"""Training a 1D-CNN on labels that were imported with the segments."""

import os
import shutil
import tempfile
from collections import Counter

from django.contrib.auth.models import User
from django.test import SimpleTestCase, override_settings
from django.urls import reverse

from battycoda_app.audio.task_modules.cnn.architectures import clear_keras_memory
from battycoda_app.audio.task_modules.cnn.preprocessing import WaveformSampleRef
from battycoda_app.audio.task_modules.cnn.splitting import collect_samples_for_species, split_samples
from battycoda_app.models import (
    ClassifierTrainingJob,
    Project,
    Recording,
    Segment,
    Segmentation,
    SegmentLabel,
    Species,
    Task,
    TaskBatch,
)
from battycoda_app.models.classification import upsert_segment_label
from battycoda_app.tests.test_base import BattycodaTestCase
from battycoda_app.tests.test_cnn_classification import _write_synthetic_wav

LABELS = ("CC", "DC", "LHQCFC")


def refs(calls):
    """calls: (recording, label) pairs"""
    return [WaveformSampleRef("/x.wav", 0, 1, label, f"source_{recording}") for recording, label in calls]


class RecordingSplitTests(SimpleTestCase):
    def test_rare_call_types_are_tested_without_sharing_recordings(self):
        # One recording has a fifth of all calls, but only a single rare one.
        calls = [("big", "CC")] * 59 + [("big", "DC")]
        calls += [(f"small{i}", label) for i in range(60) for label in ("CC", "CC", "CC", "DC")]
        for seed in range(5):
            with self.subTest(seed=seed):
                result = split_samples(refs(calls), split_mode="recording_grouped", seed=seed)
                self.assertEqual(result.effective_mode, "recording_grouped")
                train = {s.group_key for s in result.train_samples}
                test = {s.group_key for s in result.test_samples}
                self.assertTrue(train.isdisjoint(test))
                self.assertEqual(len(result.train_samples) + len(result.test_samples), len(calls))
                tested, total = Counter(s.label for s in result.test_samples), Counter(label for _, label in calls)
                for label in total:
                    self.assertAlmostEqual(tested[label] / total[label], 0.2, delta=0.05)

    def test_unknown_original_recordings_are_reported(self):
        calls = [(i, "CC" if i % 2 else "DC") for i in range(40)]
        result = split_samples(refs(calls), split_mode="recording_grouped")
        self.assertEqual(result.effective_mode, "stratified_random")
        self.assertIn("original recordings are unknown", result.fallback_reason)


@override_settings(CELERY_TASK_ALWAYS_EAGER=True, CELERY_TASK_EAGER_PROPAGATES=True)
class ImportedLabelTrainingTest(BattycodaTestCase):
    def setUp(self):
        self.media = tempfile.mkdtemp(prefix="cnn_imported_")
        self.addCleanup(shutil.rmtree, self.media, ignore_errors=True)
        self.addCleanup(clear_keras_memory)
        self.enterContext(override_settings(MEDIA_ROOT=self.media))
        os.makedirs(os.path.join(self.media, "recordings"))
        self.user = User.objects.create_user(username="importer", email="importer@example.com")
        self.client.force_login(self.user)
        self.group = self.user.profile.group
        self.scheme = Species.objects.create(name="Pteronotus fulvus", group=self.group, created_by=self.user)
        self.project = Project.objects.create(name="Pteronotus", group=self.group, created_by=self.user)

    def add_clips(self, count=30, clips_per_recording=5, project=None, user=None):
        """Create one WAV per call, as if cut from longer recordings, with imported labels."""
        user = user or self.user
        segments = []
        for i in range(count):
            name = f"recordings/clip_{user.pk}_{(project or self.project).pk}_{i}.wav"
            _write_synthetic_wav(os.path.join(self.media, name), duration_s=0.03)
            recording = Recording.objects.create(
                name=f"BatCall_{i}",
                wav_file=name,
                source_recording=f"BAT_{i // clips_per_recording}.wav",
                species=self.scheme,
                project=project or self.project,
                group=user.profile.group,
                created_by=user,
            )
            segmentation = Segmentation.objects.create(recording=recording, created_by=user)
            segment = Segment.objects.create(
                recording=recording, segmentation=segmentation, onset=0, offset=0.03, created_by=user
            )
            SegmentLabel.objects.create(
                segment=segment, scheme=self.scheme, label_text=LABELS[i % 3], provenance="imported"
            )
            segments.append(segment)
        return segments

    def collect(self, **kwargs):
        return collect_samples_for_species(self.scheme, group=self.group, **kwargs)

    def test_collects_imported_labels_of_the_own_group(self):
        self.add_clips(6)
        other = User.objects.create_user(username="other", email="other@example.com")
        self.add_clips(3, user=other)
        samples, total = self.collect()
        self.assertEqual((len(samples), total), (6, 6))
        self.assertEqual({s.group_key for s in samples}, {"source_BAT_0.wav", "source_BAT_1.wav"})

        self.assertEqual(self.collect(project_ids=[self.project.id])[1], 6)
        self.assertEqual(self.collect(project_ids=[self.project.id + 1])[1], 0)
        self.assertEqual(self.collect(batch_ids=[1])[1], 0)
        capped, total = self.collect(max_samples=3)
        self.assertEqual((len(capped), total), (3, 6))

    def test_human_annotation_replaces_the_imported_label(self):
        segment = self.add_clips(3)[0]
        recording = segment.recording
        batch = TaskBatch.objects.create(
            name="Review",
            wav_file=recording.wav_file.name,
            species=self.scheme,
            project=self.project,
            group=self.group,
            created_by=self.user,
        )
        task = Task.objects.create(
            wav_file_name=recording.name,
            onset=0,
            offset=0.03,
            species=self.scheme,
            project=self.project,
            batch=batch,
            group=self.group,
            created_by=self.user,
            source_segment=segment,
        )
        self.client.post(
            reverse("battycoda_app:annotate_task", args=[task.pk]), {"type_call": "DC", "mark_done": "1"}
        )
        self.assertEqual(SegmentLabel.objects.get(segment=segment).provenance, "human_task")
        samples, total = self.collect()
        self.assertEqual((len(samples), total), (3, 3))
        self.assertEqual(next(s.label for s in samples if s.task_id == task.pk), "DC")

    def test_predictions_never_replace_imported_labels(self):
        segment = self.add_clips(1)[0]
        fields = {"segment_id": segment.id, "scheme_id": self.scheme.id, "label_text": "DC"}
        kept, updated = upsert_segment_label(provenance="auto_accepted", confidence=0.99, **fields)
        self.assertEqual((kept.label_text, updated), ("CC", False))
        replaced, updated = upsert_segment_label(provenance="human_task", **fields)
        self.assertEqual((replaced.label_text, updated), ("DC", True))

    def test_train_from_the_species_page(self):
        self.add_clips()
        listing = self.client.get(reverse("battycoda_app:select_species_for_training"))
        self.assertContains(listing, "Pteronotus fulvus")
        url = reverse("battycoda_app:create_classifier_from_species", args=[self.scheme.id])
        page = self.client.get(url)
        self.assertContains(page, 'value="cnn" selected')
        self.assertContains(page, "30 imported labels")

        response = self.client.post(url, {"name": "KNN", "algorithm_type": "knn"})
        self.assertRedirects(response, url)
        self.assertFalse(ClassifierTrainingJob.objects.exists())

        form = {
            "name": "Raven's CNN",
            "algorithm_type": "cnn",
            "cnn_options_present": "1",
            "architecture": "cnn_3layer_gru",
            "split_mode": "recording_grouped",
            "data_scope": "selected_projects",
            "selected_project_ids": [self.project.id],
            "epochs": "1",
        }
        self.client.post(url, form)
        job = ClassifierTrainingJob.objects.get()
        self.assertEqual(job.status, "completed", job.error_message)
        self.assertEqual(job.metrics["effective_split_mode"], "recording_grouped")
        self.assertEqual((job.metrics["train_count"], job.metrics["test_count"]), (25, 5))
        self.assertEqual((job.metrics["train_recording_count"], job.metrics["test_recording_count"]), (5, 1))
        self.assertFalse(job.metrics["normalize_per_call"])
        self.assertEqual(sum(map(sum, job.metrics["confusion_matrix"]["matrix"])), 5)

    def test_labels_are_shown_on_project_and_recording_pages(self):
        recording = self.add_clips(4)[0].recording
        project_page = self.client.get(reverse("battycoda_app:project_detail", args=[self.project.id]))
        self.assertContains(project_page, "CC: 2")
        self.assertContains(project_page, "DC: 1")
        recording_page = self.client.get(reverse("battycoda_app:recording_detail", args=[recording.id]))
        self.assertContains(recording_page, "CC: 1")
        self.assertContains(recording_page, "BAT_0.wav")
