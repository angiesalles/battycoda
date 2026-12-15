"""Admin alerts must describe the request that triggered them."""

import logging

from django.contrib.auth.models import AnonymousUser, User
from django.core import mail
from django.test import RequestFactory, SimpleTestCase, override_settings

from battycoda_app.logging_handlers import UserContextAdminEmailHandler


@override_settings(
    ADMINS=[("Admin", "admin@example.com")], EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend"
)
class AdminAlertTest(SimpleTestCase):
    def test_consecutive_alerts_do_not_reuse_the_last_username(self):
        handler = UserContextAdminEmailHandler(include_html=True)
        for username in ("first", "second", "anonymous", "unknown", "no-request"):
            with self.subTest(username=username):
                record = logging.LogRecord("django.request", logging.ERROR, __file__, 1, "Upload failed", (), None)
                if username != "no-request":
                    record.request = RequestFactory().get("/")
                    if username == "anonymous":
                        record.request.user = AnonymousUser()
                    elif username != "unknown":
                        record.request.user = User(username=username)
                handler.emit(record)
                self.assertEqual(len(mail.outbox), 1)
                email = mail.outbox.pop()
                self.assertEqual(email.to, ["admin@example.com"])
                self.assertIn(f"ERROR (user: {username}): Upload failed", email.subject)
                self.assertIn("Upload failed", email.body)
                self.assertTrue(email.alternatives)
