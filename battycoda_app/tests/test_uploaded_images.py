"""Uploaded images may only reach Pillow's JPEG, PNG and GIF decoders."""

import io
import shutil
import tempfile
from unittest.mock import patch

from django.contrib.auth.models import User
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import override_settings
from django.urls import reverse
from PIL import Image

from battycoda_app.forms import SpeciesForm, UserProfileForm
from battycoda_app.tests.test_base import BattycodaTestCase


def image_upload(image_format, name=None):
    buffer = io.BytesIO()
    Image.new("RGB", (4, 4), "red").save(buffer, image_format)
    # A harmless name, so that only the content can give the format away
    return SimpleUploadedFile(name or "picture.png", buffer.getvalue(), content_type="image/png")


class UploadedImageTest(BattycodaTestCase):
    def setUp(self):
        media = tempfile.mkdtemp(prefix="images_")
        self.addCleanup(shutil.rmtree, media, ignore_errors=True)
        self.enterContext(override_settings(MEDIA_ROOT=media))
        self.user = User.objects.create_user(username="uploader", email="uploader@example.com")
        self.client.force_login(self.user)

    def upload_profile_image(self, upload):
        return self.client.post(
            reverse("battycoda_app:update_profile_ajax"),
            {"action": "upload_image", "profile_image": upload},
        ).json()

    def form_errors(self, upload):
        species = SpeciesForm({"name": "Bat"}, {"image": upload}).errors.get("image", [])
        profile = UserProfileForm({}, {"profile_image": upload}, instance=self.user.profile).errors
        return [*species, *profile.get("profile_image", [])]

    def test_common_formats_are_accepted(self):
        for image_format in ("JPEG", "PNG", "GIF"):
            with self.subTest(image_format=image_format):
                self.assertTrue(self.upload_profile_image(image_upload(image_format))["success"])
                self.assertEqual(self.form_errors(image_upload(image_format)), [])

    def test_other_formats_and_damaged_files_are_rejected(self):
        uploads = {name: image_upload(name).read() for name in ("TIFF", "BMP", "ICO", "PCX")}
        uploads["damaged"] = image_upload("PNG").read()[:40]
        uploads["text"] = b"not an image"
        for name, content in uploads.items():
            with self.subTest(name=name):
                result = self.upload_profile_image(SimpleUploadedFile("picture.png", content))
                self.assertFalse(result["success"])
                self.assertIn("JPEG, PNG, or GIF", result["error"])
                self.assertEqual(len(self.form_errors(SimpleUploadedFile("picture.png", content))), 2)

    def test_image_with_a_web_page_name_is_rejected(self):
        for name in ("picture.html", "picture.svg", "picture"):
            with self.subTest(name=name):
                self.assertFalse(self.upload_profile_image(image_upload("PNG", name))["success"])
                self.assertEqual(len(self.form_errors(image_upload("PNG", name))), 2)
        self.assertFalse(self.user.profile.profile_image)

    def test_other_decoders_never_see_the_file(self):
        with patch("PIL.TiffImagePlugin.TiffImageFile._open") as decoder:
            tiff = image_upload("TIFF").read()
            decoder.reset_mock()
            self.upload_profile_image(SimpleUploadedFile("picture.png", tiff))
            self.form_errors(SimpleUploadedFile("picture.png", tiff))
        decoder.assert_not_called()
