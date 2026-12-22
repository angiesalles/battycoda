"""Labels in imported pickle files must end up as SegmentLabels, never vanish silently."""

import io
import pickle
import zipfile
from unittest.mock import patch

import numpy as np
from django.contrib import messages
from django.contrib.auth.models import User
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import SimpleTestCase
from django.urls import reverse

from battycoda_app.audio.modules.file_utils import process_pickle_file, read_pickle_segments
from battycoda_app.models import Recording, Segmentation, SegmentLabel
from battycoda_app.models.organization import Call, Project, Species
from battycoda_app.tests.test_base import BattycodaTestCase
from battycoda_app.tests.test_views_batch_upload import AJAX_HEADERS, create_wav_zip

API_DURATION = "battycoda_app.simple_api.recording_upload.get_audio_duration"
BATCH_DURATION = "battycoda_app.views_batch_upload.file_processing.get_audio_duration"


def pickle_upload(labels, onsets=(0, 0.01), offsets=(0.005, 0.0185), name="clip.pickle"):
    data = {"onsets": list(onsets), "offsets": list(offsets), "labels": labels}
    return SimpleUploadedFile(name, pickle.dumps(data))


class ReadLabelsTests(SimpleTestCase):
    def test_labels_are_normalized(self):
        for labels in (["DC", None], [" DC ", float("nan")], ("DC", ""), np.array(["DC", ""])):
            with self.subTest(labels=labels):
                self.assertEqual(read_pickle_segments(pickle_upload(labels)).labels, ["DC", ""])

    def test_files_without_labels_still_work(self):
        source = io.BytesIO(pickle.dumps(([0], [1])))
        self.assertIsNone(read_pickle_segments(source).labels)
        source.seek(0)
        self.assertEqual(process_pickle_file(source), ([0.0], [1.0]))

    def test_source_recording_must_be_one_name(self):
        for value in (["BAT2_1.wav"], 7, "x" * 256):
            source = io.BytesIO(pickle.dumps({"onsets": [0], "offsets": [1], "source_recording": value}))
            with self.subTest(value=value), self.assertRaisesRegex(ValueError, "source_recording"):
                read_pickle_segments(source)

    def test_invalid_labels_are_rejected(self):
        for labels, error in (
            (["DC"] * 3, "3 labels for 2 segments"),
            ("DC", "must be a list"),
            (["x" * 256, ""], "255"),
        ):
            with self.subTest(error=error), self.assertRaisesRegex(ValueError, error):
                read_pickle_segments(pickle_upload(labels))


class LabelImportTest(BattycodaTestCase):
    def setUp(self):
        self.user = User.objects.create_user(username="importer", email="importer@example.com")
        self.client.force_login(self.user)
        self.group = self.user.profile.group
        self.scheme = Species.objects.create(name="Pteronotus fulvus", group=self.group, created_by=self.user)
        self.calls = {
            name: Call.objects.create(species=self.scheme, short_name=name) for name in ("CC", "DC", "LHQCFC")
        }
        self.project = Project.objects.create(name="Pteronotus", group=self.group, created_by=self.user)

    def create_recording(self, **extra):
        fields = {"species": self.scheme, "duration": 0.0185, "group": self.group, "project": self.project}
        return Recording.objects.create(name="Clip", created_by=self.user, **(fields | extra))

    def batch_upload(self, pickles):
        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, "w") as archive:
            for wav_name, data in pickles.items():
                archive.writestr(f"{wav_name}.pickle", pickle.dumps(data))
        with patch(BATCH_DURATION, return_value=0.0185):
            return self.client.post(
                reverse("battycoda_app:batch_upload_recordings"),
                {
                    "species": self.scheme.id,
                    "project": self.project.id,
                    "wav_zip": create_wav_zip(tuple(pickles)),
                    "pickle_zip": SimpleUploadedFile("pickles.zip", buffer.getvalue(), content_type="application/zip"),
                },
                **AJAX_HEADERS,
            )

    def toasts(self, response, level):
        return [str(m) for m in messages.get_messages(response.wsgi_request) if m.level == level]

    def test_batch_upload_imports_the_label_of_each_file(self):
        response = self.batch_upload(
            {
                "one.wav": {"onsets": [0], "offsets": [0.0185], "labels": ["DC"]},
                "two.wav": {"onsets": [0], "offsets": [0.0185], "labels": ["LHQCFC"]},
            }
        )
        self.assertEqual(response.json()["labels_imported"], 2)
        for recording_name, label in (("one", "DC"), ("two", "LHQCFC")):
            saved = SegmentLabel.objects.get(segment__recording__name=recording_name)
            self.assertEqual((saved.label, saved.label_text), (self.calls[label], label))
            self.assertEqual((saved.scheme, saved.provenance), (self.scheme, "imported"))
        self.assertIn("2 segment labels imported", self.toasts(response, messages.SUCCESS)[0])
        self.assertEqual(self.toasts(response, messages.WARNING), [])

        export = self.client.get(reverse("battycoda_app:export_project_segments_csv", args=[self.project.id]))
        rows = b"".join(export.streaming_content).decode().splitlines()
        self.assertEqual([row.split(",")[-3] for row in rows[1:]], ["DC", "LHQCFC"])

    def test_batch_upload_remembers_the_original_recording(self):
        pickle_data = {"onsets": [0], "offsets": [0.0185], "labels": ["DC"]}
        self.batch_upload({"one.wav": pickle_data | {"source_recording": "BAT2_1.wav"}, "two.wav": pickle_data})
        sources = Recording.objects.order_by("name").values_list("name", "source_recording")
        self.assertEqual(list(sources), [("one", "BAT2_1.wav"), ("two", "")])

    def test_batch_upload_reports_a_whole_label_column_in_every_file(self):
        """Writing df["Label"] instead of the matching rows puts every label into every pickle."""
        response = self.batch_upload({"one.wav": {"onsets": [0], "offsets": [0.0185], "labels": ["DC", "CC", "DC"]}})
        self.assertEqual(response.json()["pickle_errors"], 1)
        self.assertIn("3 labels for 1 segments", self.toasts(response, messages.WARNING)[0])
        self.assertFalse(Segmentation.objects.exists())

    def test_single_import_warns_about_labels_outside_the_scheme(self):
        recording = self.create_recording()
        url = reverse("battycoda_app:upload_pickle_segments", args=[recording.pk])
        response = self.client.post(url, {"pickle_file": pickle_upload(["DC", "<b>new</b>"])}, **AJAX_HEADERS)
        message = response.json()["message"]
        self.assertIn("Imported 2 segment labels", message)
        self.assertIn("&lt;b&gt;new&lt;/b&gt;", message)
        unknown = SegmentLabel.objects.get(label_text="<b>new</b>")
        self.assertIsNone(unknown.label)

        page = self.client.get(response.json()["redirect_url"])
        self.assertContains(page, '"label": "DC"')
        self.assertNotContains(page, "<b>new</b>")

    def test_import_without_label_scheme_keeps_segments_and_explains(self):
        recording = self.create_recording(species=None)
        url = reverse("battycoda_app:upload_pickle_segments", args=[recording.pk])
        message = self.client.post(url, {"pickle_file": pickle_upload(["DC", ""])}, **AJAX_HEADERS).json()["message"]
        self.assertIn("1 labels were not imported because the recording has no label scheme", message)
        self.assertEqual(recording.segments.count(), 2)
        self.assertFalse(SegmentLabel.objects.exists())

    def test_api_imports_labels(self):
        api_key = self.user.profile.generate_api_key()
        recording = self.create_recording()
        existing_url = reverse("battycoda_app:simple_api:upload_pickle", args=[recording.pk])
        response = self.client.post(existing_url, {"api_key": api_key, "pickle_file": pickle_upload(["DC", ""])})
        self.assertEqual(response.json()["segmentation"]["labels_imported"], 1)

        with patch(API_DURATION, return_value=0.0185):
            wav = SimpleUploadedFile("new.wav", self._wav_bytes(), content_type="audio/wav")
            response = self.client.post(
                reverse("battycoda_app:simple_api:upload_recording"),
                {
                    "api_key": api_key,
                    "name": "New",
                    "species_id": self.scheme.id,
                    "project_id": self.project.id,
                    "wav_file": wav,
                    "pickle_file": pickle_upload(["CC", "XX"]),
                },
            )
        self.assertIn("segmentation", response.json(), response.json())
        segmentation = response.json()["segmentation"]
        self.assertEqual(segmentation["labels_imported"], 2)
        self.assertIn("XX", segmentation["label_warning"])
        saved = SegmentLabel.objects.filter(segment__recording__name="New").values_list("label_text", flat=True)
        self.assertEqual(list(saved), ["CC", "XX"])

    @staticmethod
    def _wav_bytes():
        import soundfile as sf

        buffer = io.BytesIO()
        sf.write(buffer, np.zeros(800), 8000, format="WAV")
        return buffer.getvalue()
