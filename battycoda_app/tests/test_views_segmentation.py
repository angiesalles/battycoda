"""Tests for segmentation views"""

import pickle
from unittest.mock import patch

from django.contrib import messages
from django.contrib.auth.models import User
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import Client, override_settings
from django.urls import NoReverseMatch, reverse

from battycoda_app.models import Group, GroupMembership, Recording, Segmentation, UserProfile
from battycoda_app.models.organization import Project, Species
from battycoda_app.models.segmentation import Segment, SegmentationAlgorithm
from battycoda_app.tests.test_base import BattycodaTestCase


class PickleImportTest(BattycodaTestCase):
    def setUp(self):
        self.user = User.objects.create_user(username="importer", email="importer@example.com")
        self.client.force_login(self.user)
        group = self.user.profile.group
        project = Project.objects.create(name="Clips", group=group, created_by=self.user)
        self.recording = Recording.objects.create(
            name="Clip", duration=0.0185, group=group, created_by=self.user, project=project
        )
        self.url = reverse("battycoda_app:upload_pickle_segments", args=[self.recording.pk])

    def upload(self, *, start=0, end=0.0185, ajax=False, url=None):
        data = pickle.dumps({"onsets": [start], "offsets": [end]})
        headers = {"X-Requested-With": "XMLHttpRequest"} if ajax else {}
        return self.client.post(
            url or self.url, {"pickle_file": SimpleUploadedFile("clip.pickle", data)}, headers=headers
        )

    def test_form_opens_new_segmentation_and_preserves_existing_one(self):
        previous = Segmentation.objects.create(recording=self.recording, created_by=self.user)
        response = self.upload()
        imported = self.recording.segmentations.exclude(pk=previous.pk).get()
        self.assertRedirects(response, reverse("battycoda_app:segmentation_detail", args=[imported.pk]))
        self.assertEqual(imported.segments_created, 1)
        self.assertFalse(imported.manually_edited)
        self.assertEqual(imported.segments.get().offset, 0.0185)
        self.assertFalse(previous.segments.exists())

    def test_ajax_uses_new_segmentation_id(self):
        Segmentation.objects.create(recording=self.recording, created_by=self.user)
        data = self.upload(ajax=True).json()
        self.assertTrue(data["success"])
        imported = self.recording.segments.get().segmentation
        self.assertEqual(data["redirect_url"], reverse("battycoda_app:segmentation_detail", args=[imported.pk]))

    def test_form_out_of_bounds_returns_to_upload_with_error(self):
        response = self.upload(start=0.984, end=1.002)
        self.assertRedirects(response, self.url, fetch_redirect_response=False)
        self.assertIn("exceeds recording duration", str(next(iter(messages.get_messages(response.wsgi_request)))))
        self.assertFalse(self.recording.segmentations.exists())

    def test_zip_is_rejected_without_creating_a_segmentation(self):
        response = self.client.post(
            self.url,
            {"pickle_file": SimpleUploadedFile("pickles.zip", b"PK\x03\x04")},
            HTTP_X_REQUESTED_WITH="XMLHttpRequest",
        )
        self.assertFalse(response.json()["success"])
        self.assertIn("Batch Upload", response.json()["error"])
        self.assertFalse(self.recording.segmentations.exists())

    def test_missing_or_corrupt_file_returns_validation_error(self):
        for payload in (None, b"invalid", pickle.dumps(([None], [0.01]))):
            with self.subTest(payload=payload):
                files = {"pickle_file": SimpleUploadedFile("broken.pickle", payload)} if payload else {}
                response = self.client.post(self.url, files, HTTP_X_REQUESTED_WITH="XMLHttpRequest")
                self.assertFalse(response.json()["success"])
                self.assertTrue(response.json()["error"])
        self.assertFalse(self.recording.segmentations.exists())

    def test_other_group_cannot_import_via_either_url(self):
        existing = Segmentation.objects.create(recording=self.recording, created_by=self.user)
        self.client.force_login(User.objects.create_user(username="other", email="other@example.com"))
        for url in (self.url, reverse("battycoda_app:upload_pickle_to_segmentation", args=[existing.pk])):
            with self.subTest(url=url):
                response = self.upload(url=url)
                self.assertRedirects(
                    response,
                    reverse("battycoda_app:recording_detail", args=[self.recording.pk]),
                    fetch_redirect_response=False,
                )
        self.assertEqual(self.recording.segmentations.count(), 1)
        self.assertFalse(self.recording.segments.exists())

    def test_cannot_commit_an_import_without_a_success_url(self):
        with patch("battycoda_app.views_segmentation.segmentation_import.reverse", side_effect=NoReverseMatch):
            with self.assertRaises(NoReverseMatch):
                self.upload(ajax=True)
        self.assertFalse(self.recording.segmentations.exists())
        self.assertFalse(self.recording.segments.exists())

    @override_settings(VITE_FEATURES={"file_upload": True})
    def test_upload_page_renders_only_one_upload_handler(self):
        manifest = {"static/js/file_upload/index.js": {"file": "upload-test.js"}}
        with patch("battycoda_app.templatetags.vite.get_vite_manifest", return_value=manifest):
            response = self.client.get(self.url)
        self.assertContains(response, "upload-test.js", count=1)
        self.assertNotContains(response, "js/pages/pickle-upload.js")

    def test_segmentation_upload_url_uses_its_recording(self):
        existing = Segmentation.objects.create(recording=self.recording, created_by=self.user)
        url = reverse("battycoda_app:upload_pickle_to_segmentation", args=[existing.pk])
        self.assertTrue(self.upload(url=url, ajax=True).json()["success"])
        self.assertEqual(self.recording.segments.count(), 1)
        self.assertFalse(existing.segments.exists())

    def test_activation_opens_selected_segmentation(self):
        existing = Segmentation.objects.create(recording=self.recording, created_by=self.user)
        response = self.client.post(reverse("battycoda_app:activate_segmentation", args=[existing.pk]))
        self.assertRedirects(response, reverse("battycoda_app:segmentation_detail", args=[existing.pk]))

    def test_invalid_automatic_parameters_return_to_configuration(self):
        algorithm = SegmentationAlgorithm.objects.create(name="Test", algorithm_type="amplitude")
        url = reverse("battycoda_app:auto_segment_recording", args=[self.recording.pk])
        response = self.client.post(url, {"algorithm": algorithm.pk, "min_duration_ms": "0"})
        self.assertRedirects(response, url)
        self.assertFalse(self.recording.segmentations.exists())


class SegmentationListViewTest(BattycodaTestCase):
    def setUp(self):
        self.client = Client()

        # Create test user
        self.user = User.objects.create_user(username="testuser", email="test@example.com", password="password123")
        self.profile = UserProfile.objects.get(user=self.user)

        # Create a test group
        self.group = Group.objects.create(name="Test Group", description="A test group")

        # Add user to the group
        self.membership = GroupMembership.objects.create(user=self.user, group=self.group, is_admin=True)

        # Set as active group
        self.profile.group = self.group
        # is_current_group_admin is derived from GroupMembership.is_admin
        self.profile.save()

        # Create a species and project
        self.species = Species.objects.create(
            name="Test Species",
            group=self.group,
            created_by=self.user,
        )
        self.project = Project.objects.create(
            name="Test Project",
            group=self.group,
            created_by=self.user,
        )

        # Create a recording
        self.recording = Recording.objects.create(
            name="Test Recording",
            project=self.project,
            species=self.species,
            group=self.group,
            created_by=self.user,
        )

        # Create a segmentation algorithm
        self.algorithm = SegmentationAlgorithm.objects.create(
            name="Test Algorithm",
            algorithm_type="amplitude",
        )

        # Create a segmentation
        self.segmentation = Segmentation.objects.create(
            recording=self.recording,
            algorithm=self.algorithm,
            status="completed",
            created_by=self.user,
        )

        # URL paths
        self.segmentation_list_url = reverse("battycoda_app:segmentation_list")

    def test_segmentation_list_view_authenticated(self):
        """Authenticated users should see the segmentation list"""
        self.client.login(username="testuser", password="password123")
        response = self.client.get(self.segmentation_list_url)
        self.assertEqual(response.status_code, 200)
        self.assertTemplateUsed(response, "segmentations/segmentation_list.html")

    def test_segmentation_list_view_unauthenticated(self):
        """Unauthenticated users should be redirected"""
        response = self.client.get(self.segmentation_list_url)
        self.assertEqual(response.status_code, 302)


class SegmentationDetailViewTest(BattycodaTestCase):
    def setUp(self):
        self.client = Client()

        # Create test users
        self.user = User.objects.create_user(username="testuser", email="test@example.com", password="password123")
        self.profile = UserProfile.objects.get(user=self.user)

        self.user2 = User.objects.create_user(username="testuser2", email="test2@example.com", password="password123")

        # Create a test group
        self.group = Group.objects.create(name="Test Group", description="A test group")

        # Add user to the group
        self.membership = GroupMembership.objects.create(user=self.user, group=self.group, is_admin=True)

        # Set as active group
        self.profile.group = self.group
        # is_current_group_admin is derived from GroupMembership.is_admin
        self.profile.save()

        # Create a species and project
        self.species = Species.objects.create(
            name="Test Species",
            group=self.group,
            created_by=self.user,
        )
        self.project = Project.objects.create(
            name="Test Project",
            group=self.group,
            created_by=self.user,
        )

        # Create a recording
        self.recording = Recording.objects.create(
            name="Test Recording",
            project=self.project,
            species=self.species,
            group=self.group,
            created_by=self.user,
        )

        # Create a segmentation algorithm
        self.algorithm = SegmentationAlgorithm.objects.create(
            name="Test Algorithm",
            algorithm_type="amplitude",
        )

        # Create a segmentation
        self.segmentation = Segmentation.objects.create(
            recording=self.recording,
            algorithm=self.algorithm,
            status="completed",
            created_by=self.user,
        )

        # URL paths
        self.segmentation_detail_url = reverse("battycoda_app:segmentation_detail", args=[self.segmentation.id])

    def test_segmentation_detail_view_owner(self):
        """Segmentation owner should see the detail view"""
        self.client.login(username="testuser", password="password123")
        response = self.client.get(self.segmentation_detail_url)
        self.assertEqual(response.status_code, 200)
        self.assertTemplateUsed(response, "segmentations/segmentation_detail.html")

    def test_segmentation_detail_view_unauthenticated(self):
        """Unauthenticated users should be redirected"""
        response = self.client.get(self.segmentation_detail_url)
        self.assertEqual(response.status_code, 302)


class CreateSegmentationViewTest(BattycodaTestCase):
    def setUp(self):
        self.client = Client()

        # Create test user
        self.user = User.objects.create_user(username="testuser", email="test@example.com", password="password123")
        self.profile = UserProfile.objects.get(user=self.user)

        # Create a test group
        self.group = Group.objects.create(name="Test Group", description="A test group")

        # Add user to the group
        self.membership = GroupMembership.objects.create(user=self.user, group=self.group, is_admin=True)

        # Set as active group
        self.profile.group = self.group
        # is_current_group_admin is derived from GroupMembership.is_admin
        self.profile.save()

        # Create a species and project
        self.species = Species.objects.create(
            name="Test Species",
            group=self.group,
            created_by=self.user,
        )
        self.project = Project.objects.create(
            name="Test Project",
            group=self.group,
            created_by=self.user,
        )

        # Create a recording
        self.recording = Recording.objects.create(
            name="Test Recording",
            project=self.project,
            species=self.species,
            group=self.group,
            created_by=self.user,
        )

        # URL paths
        self.create_segmentation_url = reverse("battycoda_app:create_segmentation")

    def test_create_segmentation_with_recording(self):
        """Create segmentation with a recording parameter should create a segmentation"""
        self.client.login(username="testuser", password="password123")
        url = f"{self.create_segmentation_url}?recording={self.recording.id}"
        response = self.client.get(url)
        # Should redirect to the new segmentation detail
        self.assertEqual(response.status_code, 302)
        # A segmentation should have been created
        self.assertTrue(Segmentation.objects.filter(recording=self.recording).exists())

    def test_create_segmentation_without_recording(self):
        """Create segmentation without recording should redirect to recording list"""
        self.client.login(username="testuser", password="password123")
        response = self.client.get(self.create_segmentation_url)
        # Should redirect to recording list
        self.assertEqual(response.status_code, 302)

    def test_create_segmentation_view_unauthenticated(self):
        """Unauthenticated users should be redirected"""
        response = self.client.get(self.create_segmentation_url)
        self.assertEqual(response.status_code, 302)


class SegmentManagementViewTest(BattycodaTestCase):
    def setUp(self):
        self.client = Client()

        # Create test user
        self.user = User.objects.create_user(username="testuser", email="test@example.com", password="password123")
        self.profile = UserProfile.objects.get(user=self.user)

        # Create a test group
        self.group = Group.objects.create(name="Test Group", description="A test group")

        # Add user to the group
        self.membership = GroupMembership.objects.create(user=self.user, group=self.group, is_admin=True)

        # Set as active group
        self.profile.group = self.group
        # is_current_group_admin is derived from GroupMembership.is_admin
        self.profile.save()

        # Create a species and project
        self.species = Species.objects.create(
            name="Test Species",
            group=self.group,
            created_by=self.user,
        )
        self.project = Project.objects.create(
            name="Test Project",
            group=self.group,
            created_by=self.user,
        )

        # Create a recording
        self.recording = Recording.objects.create(
            name="Test Recording",
            project=self.project,
            species=self.species,
            group=self.group,
            created_by=self.user,
        )

        # Create a segmentation algorithm
        self.algorithm = SegmentationAlgorithm.objects.create(
            name="Test Algorithm",
            algorithm_type="amplitude",
        )

        # Create a segmentation
        self.segmentation = Segmentation.objects.create(
            recording=self.recording,
            algorithm=self.algorithm,
            status="completed",
            created_by=self.user,
        )

        # Create a segment
        self.segment = Segment.objects.create(
            recording=self.recording,
            segmentation=self.segmentation,
            onset=0.0,
            offset=1.0,
            created_by=self.user,
        )

    def test_edit_segment_view_post(self):
        """Edit segment POST should work for authenticated users"""
        self.client.login(username="testuser", password="password123")
        edit_segment_url = reverse(
            "battycoda_app:edit_segment",
            args=[self.segmentation.id, self.segment.id],
        )
        # Edit segment is an AJAX endpoint, so POST with form data
        response = self.client.post(
            edit_segment_url,
            {
                "onset": 0.5,
                "offset": 1.5,
            },
        )
        self.assertIn(response.status_code, [200, 400])  # 200 success, 400 form errors


class SegmentationBatchViewTest(BattycodaTestCase):
    def setUp(self):
        self.client = Client()

        # Create test user
        self.user = User.objects.create_user(username="testuser", email="test@example.com", password="password123")
        self.profile = UserProfile.objects.get(user=self.user)

        # Create a test group
        self.group = Group.objects.create(name="Test Group", description="A test group")

        # Add user to the group
        self.membership = GroupMembership.objects.create(user=self.user, group=self.group, is_admin=True)

        # Set as active group
        self.profile.group = self.group
        # is_current_group_admin is derived from GroupMembership.is_admin
        self.profile.save()

        # Create a species and project
        self.species = Species.objects.create(
            name="Test Species",
            group=self.group,
            created_by=self.user,
        )
        self.project = Project.objects.create(
            name="Test Project",
            group=self.group,
            created_by=self.user,
        )

        # URL paths
        self.batch_segmentation_url = reverse("battycoda_app:batch_segmentation")

    def test_batch_segmentation_view_get(self):
        """GET request should show the batch segmentation form"""
        self.client.login(username="testuser", password="password123")
        response = self.client.get(self.batch_segmentation_url)
        self.assertEqual(response.status_code, 200)
        self.assertTemplateUsed(response, "segmentations/batch_segmentation.html")

    def test_batch_segmentation_view_unauthenticated(self):
        """Unauthenticated users should be redirected"""
        response = self.client.get(self.batch_segmentation_url)
        self.assertEqual(response.status_code, 302)
