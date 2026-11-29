from django import forms
from django.db import models

from .models.organization import Species
from .models.recording import Recording
from .models.user import UserProfile


class RecordingEditForm(forms.ModelForm):
    """Form for editing recordings (allows assigning a default scheme/species if previously unset)."""

    recorded_date = forms.DateField(
        widget=forms.DateInput(attrs={"type": "date"}), required=False, help_text="Date when the recording was made"
    )

    class Meta:
        model = Recording
        fields = [
            "name",
            "description",
            "recorded_date",
            "location",
            "equipment",
            "environmental_conditions",
            "species",
            "subject_taxon",
            "project",
        ]
        widgets = {
            "name": forms.TextInput(attrs={"class": "form-control"}),
            "description": forms.Textarea(attrs={"rows": 3, "class": "form-control"}),
            "environmental_conditions": forms.Textarea(attrs={"rows": 3, "class": "form-control"}),
            "species": forms.Select(attrs={"class": "form-select", "size": "1"}),
            "subject_taxon": forms.TextInput(attrs={"class": "form-control"}),
            "project": forms.Select(attrs={"class": "form-select", "size": "1"}),
        }

    def __init__(self, *args, **kwargs):
        self.user = kwargs.pop("user", None)
        super().__init__(*args, **kwargs)

        self.fields["species"].required = False
        self.fields["species"].empty_label = "Unknown / Multi-Species Audio"
        self.fields["subject_taxon"].required = False
        self.fields["project"].empty_label = "Select a project"

        # Store user profile for validation
        self.profile = None

        if self.user:
            # Get or create user profile
            self.profile, created = UserProfile.objects.get_or_create(user=self.user)

            # Filter projects and schemes by user's group
            if self.profile.group:
                self.fields["project"].queryset = self.fields["project"].queryset.filter(group=self.profile.group)
                self.fields["species"].queryset = Species.objects.filter(
                    models.Q(is_system=True) | models.Q(group=self.profile.group)
                ).order_by("name")
