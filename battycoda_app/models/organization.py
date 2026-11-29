"""Organization models for BattyCoda application."""

import os
from datetime import datetime

from django.contrib.auth.models import User
from django.db import models

from .user import Group


def get_species_image_path(instance, filename):
    """
    Generate a unique path for species images.
    Format: species_images/user_<user_id>/species_<species_id>/<timestamp>_<filename>
    This ensures:
    1. Separation by user
    2. Separation by species
    3. Timestamp to avoid name collisions
    4. Original filename preserved for reference
    """
    # Extract file extension
    ext = os.path.splitext(filename)[1].lower()

    # Generate a timestamp
    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")

    # Use the user ID and create a timestamp-based filename
    user_id = instance.created_by.id if instance.created_by else "unknown"
    species_id = instance.id if instance.id else "new"

    # Create a clean filename (remove special characters)
    clean_filename = "".join(c for c in os.path.splitext(filename)[0] if c.isalnum() or c in "_- ")
    clean_filename = clean_filename.replace(" ", "_")

    # Format: user_<id>/species_<id>/<timestamp>_<clean_filename><ext>
    return f"species_images/user_{user_id}/species_{species_id}/{timestamp}_{clean_filename}{ext}"


class Project(models.Model):
    """Project model for research projects."""

    name = models.CharField(max_length=255)
    description = models.TextField(blank=True, default="")
    created_at = models.DateTimeField(auto_now_add=True)
    created_by = models.ForeignKey(User, on_delete=models.CASCADE, related_name="projects")
    group = models.ForeignKey(Group, on_delete=models.CASCADE, related_name="projects", null=True)

    class Meta:
        ordering = ["name"]
        unique_together = [("name", "group")]

    def __str__(self):
        return self.name


class Species(models.Model):
    """Label scheme / repertoire model (generalized in-place from Species)."""

    DIMENSION_CHOICES = (
        ("call_type", "Call Repertoire / Call Type"),
        ("species", "Species Identification"),
        ("sex", "Caller Sex"),
        ("individual", "Individual Identity"),
        ("behavior", "Behavioral Context"),
        ("age_class", "Age Class"),
        ("quality", "Signal Quality"),
        ("custom", "Custom Category"),
    )

    name = models.CharField(max_length=100)
    description = models.TextField(blank=True, default="")
    dimension = models.CharField(
        max_length=32,
        choices=DIMENSION_CHOICES,
        default="call_type",
        help_text="Semantic category of labels in this scheme",
    )
    axis_label = models.CharField(
        max_length=60,
        default="Call Type",
        help_text="Heading and export column label for options in this scheme (e.g., Call Type, Species, Sex, Syllable)",
    )
    subject_taxon = models.CharField(
        max_length=120,
        blank=True,
        default="",
        help_text="Optional organism/taxon name this scheme applies to (blank for multi-species or universal schemes)",
    )
    image = models.ImageField(upload_to=get_species_image_path, blank=True, null=True)
    created_at = models.DateTimeField(auto_now_add=True)
    created_by = models.ForeignKey(User, on_delete=models.CASCADE, related_name="species", null=True, blank=True)
    group = models.ForeignKey(Group, on_delete=models.CASCADE, related_name="species", null=True, blank=True)
    is_system = models.BooleanField(
        default=False, help_text="Designates whether this is a system-wide species available to all users"
    )

    detail_padding_start_ms = models.IntegerField(
        default=8, help_text="Padding in milliseconds before the call in detail view spectrograms"
    )
    detail_padding_end_ms = models.IntegerField(
        default=8, help_text="Padding in milliseconds after the call in detail view spectrograms"
    )
    overview_padding_start_ms = models.IntegerField(
        default=500, help_text="Padding in milliseconds before the call in overview spectrograms"
    )
    overview_padding_end_ms = models.IntegerField(
        default=500, help_text="Padding in milliseconds after the call in overview spectrograms"
    )

    class Meta:
        verbose_name_plural = "Species"
        ordering = ["name"]
        unique_together = [("name", "group")]

    def __str__(self):
        if self.is_system:
            return f"{self.name} (System)"
        return self.name

    @property
    def effective_axis_label(self) -> str:
        """Human-readable label heading for UI panels and CSV exports."""
        return (self.axis_label or "").strip() or "Label"

    @property
    def is_species_scheme(self) -> bool:
        """Return True when labels in this scheme identify species."""
        return self.dimension == "species"

    @property
    def dimension_badge_class(self) -> str:
        """Bootstrap badge CSS class for displaying scheme dimension."""
        badge_map = {
            "species": "bg-primary",
            "call_type": "bg-success",
            "sex": "bg-info text-dark",
            "individual": "bg-warning text-dark",
            "behavior": "bg-secondary",
            "age_class": "bg-dark",
            "quality": "bg-secondary",
            "custom": "bg-primary",
        }
        return badge_map.get(self.dimension, "bg-secondary")

    def can_modify_calls(self):
        """
        Check if this species' call types can be fully modified (add AND delete).
        Returns False if there are classifiers linked to this species or if it's a system species.
        """
        # System species can't be modified
        if self.is_system:
            return False

        # Import here to avoid circular imports
        from .classification import Classifier

        return not Classifier.objects.filter(species=self).exists()

    def can_add_calls(self):
        """
        Check if new call types can be added to this species.
        Returns True unless it's a system species.
        Adding calls is always allowed because new calls will simply have NaN probabilities
        for existing classification results.
        """
        return not self.is_system

    def can_delete_calls(self):
        """
        Check if call types can be deleted from this species.
        Returns False if there are classifiers linked to this species or if it's a system species.
        Deletion is blocked because existing classification results reference those calls.
        """
        return self.can_modify_calls()

    @classmethod
    def get_available_for_user(cls, user):
        """
        Get all species available to a user, including system species
        and those belonging to the user's group.
        """
        if not user or not hasattr(user, "profile"):
            return cls.objects.none()

        # Get system species and species for the user's group
        if user.profile.group:
            return cls.objects.filter(models.Q(is_system=True) | models.Q(group=user.profile.group)).order_by("name")
        else:
            return cls.objects.filter(
                models.Q(is_system=True) | models.Q(created_by=user, group__isnull=True)
            ).order_by("name")


class Call(models.Model):
    """Label option within a LabelScheme (generalized in-place from Call)."""

    species = models.ForeignKey(Species, on_delete=models.CASCADE, related_name="calls")
    short_name = models.CharField(max_length=100)
    long_name = models.CharField(max_length=255, blank=True, default="")
    display_order = models.PositiveSmallIntegerField(
        default=0, help_text="Sort priority when displaying labels (lower numbers appear first)"
    )
    linked_scheme = models.ForeignKey(
        Species,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="parent_labels",
        help_text="Optional downstream Label Scheme for cascaded classification (e.g., Species -> Call Repertoire)",
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["display_order", "short_name"]
        unique_together = ["species", "short_name"]

    def __str__(self):
        return f"{self.species.name} - {self.short_name}"

    @property
    def scheme(self):
        """Alias for species (the parent LabelScheme)."""
        return self.species

    def can_be_deleted(self):
        """
        Check if this call type can be safely deleted.
        Returns False if it belongs to a species that has classifiers.
        """
        # Check if the species is linked to any classifiers
        return self.species.can_modify_calls()


# Domain aliases for the generalized Label Scheme -> Label architecture
LabelScheme = Species
Label = Call
