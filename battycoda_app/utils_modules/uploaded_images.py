"""Checks for images uploaded by users."""

from pathlib import Path

from django import forms
from django.core.exceptions import ValidationError
from PIL import Image

# Pillow can read dozens of formats, and rarely used ones are a regular source of security
# holes. Naming the formats keeps uploads away from all other decoders.
ALLOWED_IMAGE_FORMATS = ("JPEG", "PNG", "GIF")
# The web server derives the content type from the extension, so "x.html" would be served as a page.
ALLOWED_IMAGE_EXTENSIONS = (".jpg", ".jpeg", ".png", ".gif")
INVALID_IMAGE_MESSAGE = "Invalid image format. Please upload a JPEG, PNG, or GIF."


def is_allowed_image(image_file):
    """Return True if the file is an intact image in one of the allowed formats, and named like one."""
    if Path(image_file.name).suffix.lower() not in ALLOWED_IMAGE_EXTENSIONS:
        return False
    try:
        Image.open(image_file, formats=ALLOWED_IMAGE_FORMATS).verify()
    except Exception:
        # Damaged files make Pillow raise many different exceptions
        return False
    finally:
        image_file.seek(0)
    return True


class UploadedImageField(forms.ImageField):
    """ImageField that rejects other formats before Django hands the file to every Pillow decoder."""

    def to_python(self, data):
        if data not in self.empty_values and not is_allowed_image(data):
            raise ValidationError(INVALID_IMAGE_MESSAGE, code="invalid_image")
        return super().to_python(data)
