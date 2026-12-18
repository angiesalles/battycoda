"""
Tests for status notifications (battycoda_app/signals.py).

A notification is sent when a segmentation, classification run or training job changes
to completed or failed, and not on later saves that leave the status unchanged.
"""

from django.contrib.auth.models import User

from battycoda_app.models import ClassificationRun, Group, Project, Recording, Segment, Segmentation, Species
from battycoda_app.models.notification import UserNotification
from battycoda_app.tests.test_base import BattycodaTestCase


class StatusNotificationTests(BattycodaTestCase):
    def setUp(self):
        self.user = User.objects.create_user(username="notified", email="notified@example.com")
        self.group = Group.objects.create(name="Notification Group")
        self.species = Species.objects.create(name="Notification Species", created_by=self.user, group=self.group)
        self.project = Project.objects.create(name="Notification Project", created_by=self.user, group=self.group)
        self.recording = Recording.all_objects.create(
            name="Clip",
            species=self.species,
            project=self.project,
            group=self.group,
            created_by=self.user,
        )

    def notifications(self, notification_type):
        return UserNotification.objects.filter(user=self.user, notification_type=notification_type).count()

    def test_imported_segmentation_with_segments_sends_no_notifications(self):
        """Imports create segmentations already completed; adding segments re-saves them, which must not notify."""
        segmentation = Segmentation.objects.create(
            recording=self.recording, name="Imported", status="completed", created_by=self.user
        )
        for i in range(3):
            Segment.objects.create(
                recording=self.recording,
                segmentation=segmentation,
                onset=0.1 * i,
                offset=0.1 * i + 0.05,
                created_by=self.user,
            )
        segmentation.segments_created = 3
        segmentation.save()

        self.assertEqual(self.notifications("segmentation"), 0)

    def test_segmentation_notifies_once_when_it_completes(self):
        segmentation = Segmentation.objects.create(
            recording=self.recording, name="Detected", status="in_progress", created_by=self.user
        )
        segmentation.status = "completed"
        segmentation.save()
        segmentation.manually_edited = True
        segmentation.save()

        self.assertEqual(self.notifications("segmentation"), 1)

    def test_classification_run_notifies_once_when_it_completes(self):
        segmentation = Segmentation.objects.create(
            recording=self.recording, name="Seg", status="completed", created_by=self.user
        )
        run = ClassificationRun.objects.create(
            name="Run", segmentation=segmentation, status="queued", created_by=self.user, group=self.group
        )
        for status in ("in_progress", "completed", "completed"):
            run.status = status
            run.save()

        self.assertEqual(self.notifications("classification"), 1)

    def test_classification_run_failure_notifies_once(self):
        segmentation = Segmentation.objects.create(
            recording=self.recording, name="Seg", status="completed", created_by=self.user
        )
        run = ClassificationRun.objects.create(
            name="Run", segmentation=segmentation, status="in_progress", created_by=self.user, group=self.group
        )
        run.status = "failed"
        run.save()
        run.error_message = "details"
        run.save(update_fields=["error_message"])

        self.assertEqual(self.notifications("classification"), 1)
