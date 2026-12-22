"""Classification models for BattyCoda application."""

from django.contrib.auth.models import User
from django.core.exceptions import ValidationError
from django.db import models

from battycoda_app.audio.task_modules.cnn import CNN_CLASSIFICATION_TASK

from .organization import Call, Species
from .user import Group

# Shared status choices for job-tracking models
# ClassificationRun extends this with "queued" status
BASE_JOB_STATUS_CHOICES = (
    ("pending", "Pending"),
    ("in_progress", "In Progress"),
    ("completed", "Completed"),
    ("failed", "Failed"),
)


class Classifier(models.Model):
    """Classifier model for storing algorithm information."""

    name = models.CharField(max_length=255, help_text="Name of the classification algorithm")
    description = models.TextField(blank=True, default="", help_text="Description of how the algorithm works")

    # Response format choices
    RESPONSE_FORMAT_CHOICES = (
        ("full_probability", "Full Probability Distribution"),
        ("highest_only", "Highest Probability Only"),
    )
    response_format = models.CharField(
        max_length=20, choices=RESPONSE_FORMAT_CHOICES, help_text="Format of the response returned by this algorithm"
    )

    # Celery task to call
    celery_task = models.CharField(
        max_length=255,
        help_text="Fully qualified Celery task name to execute this algorithm",
        default="battycoda_app.audio.task_modules.classification_tasks.run_classification",
    )

    # External service parameters
    service_url = models.CharField(
        max_length=255, blank=True, default="", help_text="URL of the external service, if applicable"
    )
    endpoint = models.CharField(max_length=255, blank=True, default="", help_text="Endpoint path for the service")

    # Source task batch (if this classifier was created from a task batch)
    source_task_batch = models.ForeignKey(
        "battycoda_app.TaskBatch",
        on_delete=models.SET_NULL,
        related_name="derived_classifiers",
        null=True,
        blank=True,
        help_text="The task batch that was used to train this classifier",
    )

    # Model file path if this is a custom trained classifier
    model_file = models.CharField(
        max_length=512, blank=True, default="", help_text="Path to the model file for custom trained classifiers"
    )

    # Base classifier used when fine-tuning a pre-trained CNN
    base_classifier = models.ForeignKey(
        "self",
        on_delete=models.SET_NULL,
        related_name="finetuned_classifiers",
        null=True,
        blank=True,
        help_text="Base CNN classifier that was fine-tuned to create this classifier",
    )

    # Label scheme (generalized from species) this classifier outputs
    species = models.ForeignKey(
        Species,
        on_delete=models.PROTECT,  # Prevent deletion of species/scheme used by a classifier
        related_name="classifiers",
        null=True,
        blank=True,
        help_text="Label scheme whose labels this classifier predicts. Once set, this cannot be changed.",
    )
    expected_taxon = models.CharField(
        max_length=120,
        blank=True,
        default="",
        help_text="Optional organism/taxon hint for UI recommendations (advisory, does not block runs)",
    )

    # Admin only flag
    is_active = models.BooleanField(default=True, help_text="Whether this classifier is currently active")
    created_at = models.DateTimeField(auto_now_add=True)
    created_by = models.ForeignKey(
        User,
        on_delete=models.CASCADE,
        related_name="created_classifiers",
        null=True,
        blank=True,
        help_text="User who created this classifier",
    )
    group = models.ForeignKey(
        Group,
        on_delete=models.SET_NULL,
        related_name="classifiers",
        null=True,
        blank=True,
        help_text="Group that owns this classifier. If null, it's available to all groups",
    )

    class Meta:
        ordering = ["name"]

    def __str__(self):
        return self.name

    def save(self, *args, **kwargs):
        """Override save to enforce validation"""
        self.clean()
        super().save(*args, **kwargs)

    def clean(self):
        """Validate the model before saving"""
        # If this is an existing classifier with a species already set
        if self.pk:
            # Only fetch the species_id, not the full object
            original_species_id = Classifier.objects.filter(pk=self.pk).values_list("species_id", flat=True).first()
            # Check if species is being changed and was previously set
            if original_species_id and self.species_id != original_species_id:
                raise ValidationError(
                    {
                        "species": "Cannot change the species of an existing classifier. "
                        "The classifier is tied to the call types of its species."
                    }
                )

    @property
    def label_scheme(self):
        """Alias for species (the output LabelScheme this classifier predicts)."""
        return self.species

    @property
    def is_cnn(self) -> bool:
        """Return True if this classifier runs on the Python 1D-CNN backend."""
        return self.celery_task == CNN_CLASSIFICATION_TASK or bool(
            self.model_file and self.model_file.lower().endswith(".keras")
        )

    @property
    def origin_label(self) -> str:
        """Human-readable badge label describing how this classifier was created."""
        if self.is_cnn:
            if self.base_classifier_id:
                return "Fine-Tuned CNN"
            if self.model_file and "uploaded_cnn_" in self.model_file:
                return "Uploaded CNN"
            return "1D-CNN"
        if self.source_task_batch_id or (self.model_file and "models/classifiers/" in self.model_file):
            return "Custom Trained"
        return "Built-in"

    @property
    def origin_badge_class(self) -> str:
        """Bootstrap badge CSS class corresponding to origin_label."""
        if self.is_cnn:
            if self.base_classifier_id:
                return "bg-info text-dark"
            if self.model_file and "uploaded_cnn_" in self.model_file:
                return "bg-warning text-dark"
            return "bg-success"
        if self.source_task_batch_id or (self.model_file and "models/classifiers/" in self.model_file):
            return "bg-success"
        return "bg-primary"


class ClassificationRun(models.Model):
    """Classification run model for tracking automated classification jobs."""

    name = models.CharField(max_length=255)
    segmentation = models.ForeignKey(
        "battycoda_app.Segmentation", on_delete=models.CASCADE, related_name="classification_runs"
    )
    created_at = models.DateTimeField(auto_now_add=True)
    created_by = models.ForeignKey(User, on_delete=models.CASCADE, related_name="classification_runs")
    group = models.ForeignKey(Group, on_delete=models.CASCADE, related_name="classification_runs", null=True)

    # Algorithm type - uses same choices as Classifier.response_format
    algorithm_type = models.CharField(
        max_length=20,
        choices=Classifier.RESPONSE_FORMAT_CHOICES,
        default="highest_only",
        help_text="Whether the algorithm returns full probability distributions or only the highest probability",
    )

    # Link to the classifier used
    classifier = models.ForeignKey(
        Classifier,
        on_delete=models.CASCADE,
        related_name="classification_runs",
        null=True,
        blank=True,
        help_text="The classifier algorithm used for this classification run",
    )
    label_scheme = models.ForeignKey(
        Species,
        on_delete=models.PROTECT,
        related_name="scheme_classification_runs",
        null=True,
        blank=True,
        help_text="Target Label Scheme whose labels this classification run predicts",
    )
    segment_filter = models.JSONField(
        blank=True,
        null=True,
        help_text="Optional filter restricting classification to segments matching a prior scheme/label condition",
    )

    # Extends BASE_JOB_STATUS_CHOICES with "queued" for queue-based processing
    STATUS_CHOICES = (("queued", "Queued"),) + BASE_JOB_STATUS_CHOICES
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default="pending")
    progress = models.FloatField(default=0.0, help_text="Progress percentage from 0-100")
    error_message = models.TextField(blank=True, default="")
    features_file = models.CharField(
        max_length=512, blank=True, default="", help_text="Path to the exported features CSV file"
    )

    class Meta:
        ordering = ["-created_at"]

    def __str__(self):
        return f"{self.name} - {self.segmentation.recording.name}"

    def save(self, *args, **kwargs):
        """Auto-populate label_scheme from classifier or recording when omitted."""
        if not self.label_scheme_id and kwargs.get("update_fields") is None:
            if self.classifier_id and self.classifier and self.classifier.species_id:
                self.label_scheme = self.classifier.species
            elif (
                self.segmentation_id
                and self.segmentation
                and self.segmentation.recording_id
                and self.segmentation.recording.species_id
            ):
                self.label_scheme_id = self.segmentation.recording.species_id
        super().save(*args, **kwargs)

    @property
    def effective_label_scheme(self):
        """Resolve the target LabelScheme for this run, with safe fallback to classifier or recording."""
        if self.label_scheme_id and self.label_scheme:
            return self.label_scheme
        if self.classifier_id and self.classifier and self.classifier.species_id:
            return self.classifier.species
        if self.segmentation_id and self.segmentation and self.segmentation.recording:
            return self.segmentation.recording.species
        return None


class ClassificationResult(models.Model):
    """Classification Result model for storing individual call classification probabilities."""

    classification_run = models.ForeignKey(ClassificationRun, on_delete=models.CASCADE, related_name="results")
    segment = models.ForeignKey(
        "battycoda_app.Segment", on_delete=models.CASCADE, related_name="classification_results"
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["segment__onset"]

    def __str__(self):
        return f"Classification for {self.segment}"


class CallProbability(models.Model):
    """Call probability model for storing probability for each call type."""

    classification_result = models.ForeignKey(
        ClassificationResult, on_delete=models.CASCADE, related_name="probabilities"
    )
    call = models.ForeignKey(Call, on_delete=models.CASCADE, related_name="probabilities")
    probability = models.FloatField(help_text="Probability value between 0-1")

    class Meta:
        ordering = ["-probability"]

    def __str__(self):
        return f"{self.call.short_name}: {self.probability:.2f}"


class ClassifierTrainingJob(models.Model):
    """Model for tracking the training of custom classifiers from task batches."""

    name = models.CharField(max_length=255, help_text="Name for this training job")
    description = models.TextField(blank=True, default="", help_text="Description of the training job")
    task_batch = models.ForeignKey(
        "battycoda_app.TaskBatch",
        on_delete=models.CASCADE,
        related_name="training_jobs",
        null=True,
        blank=True,
        help_text="The task batch used for training this classifier (null if trained from folder)",
    )
    created_at = models.DateTimeField(auto_now_add=True)
    created_by = models.ForeignKey(User, on_delete=models.CASCADE, related_name="training_jobs")
    group = models.ForeignKey(Group, on_delete=models.CASCADE, related_name="training_jobs", null=True)

    # Classifier settings
    response_format = models.CharField(
        max_length=20,
        choices=Classifier.RESPONSE_FORMAT_CHOICES,
        default="highest_only",
        help_text="Format of the response returned by this classifier",
    )

    # Reference to resulting classifier (set when training completes)
    classifier = models.ForeignKey(
        Classifier,
        on_delete=models.SET_NULL,
        related_name="training_job",
        null=True,
        blank=True,
        help_text="The classifier created by this training job (set after successful completion)",
    )

    # Training parameters (can be extended as needed)
    parameters = models.JSONField(blank=True, null=True, help_text="JSON with training parameters")

    # Evaluation metrics produced by training (accuracy, top-2, thresholds, confusion matrix, etc.)
    metrics = models.JSONField(
        blank=True,
        null=True,
        help_text="Evaluation metrics from training (accuracy, top-2, thresholds, confusion matrix)",
    )

    # Status tracking - uses shared base choices
    STATUS_CHOICES = BASE_JOB_STATUS_CHOICES
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default="pending")
    progress = models.FloatField(default=0.0, help_text="Progress percentage from 0-100")
    error_message = models.TextField(blank=True, default="")

    class Meta:
        ordering = ["-created_at"]

    def __str__(self):
        if self.task_batch:
            return f"{self.name} - {self.task_batch.name}"
        return self.name


class SegmentLabel(models.Model):
    """Canonical resolved attribution for a single Segment along one LabelScheme axis."""

    PROVENANCE_CHOICES = (
        ("human_task", "Human Annotation"),
        ("auto_accepted", "Accepted Classifier Prediction"),
        ("cluster_mapping", "Cluster Mapping"),
        ("imported", "Imported Pickle/CSV"),
    )

    segment = models.ForeignKey("battycoda_app.Segment", on_delete=models.CASCADE, related_name="segment_labels")
    scheme = models.ForeignKey(Species, on_delete=models.CASCADE, related_name="segment_labels")
    label = models.ForeignKey(Call, on_delete=models.SET_NULL, null=True, blank=True, related_name="segment_labels")
    label_text = models.CharField(max_length=255)
    confidence = models.FloatField(null=True, blank=True)
    provenance = models.CharField(max_length=24, choices=PROVENANCE_CHOICES, default="human_task")
    source_task = models.ForeignKey(
        "battycoda_app.Task",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="produced_segment_labels",
    )
    source_result = models.ForeignKey(
        ClassificationResult,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="produced_segment_labels",
    )
    updated_by = models.ForeignKey(
        User,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="updated_segment_labels",
    )
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        unique_together = [("segment", "scheme")]
        ordering = ["segment__onset", "scheme__name"]
        indexes = [
            models.Index(fields=["scheme", "label_text"]),
            models.Index(fields=["segment", "provenance"]),
        ]

    def __str__(self):
        return f"Segment #{self.segment_id} [{self.scheme.effective_axis_label}={self.label_text}]"


# A label is never replaced by one from a less trusted source. Sources not listed are automated.
LABEL_TRUST = {"human_task": 2, "imported": 1}


def upsert_segment_label(
    *,
    segment_id: int,
    scheme_id: int,
    label_text: str,
    provenance: str,
    label_id: int | None = None,
    confidence: float | None = None,
    source_task_id: int | None = None,
    source_result_id: int | None = None,
    updated_by_id: int | None = None,
    overwrite_human: bool = False,
) -> tuple[SegmentLabel | None, bool]:
    """Create or update a SegmentLabel while protecting human and imported labels from automated overwrites."""
    cleaned = (label_text or "").strip()
    if not segment_id or not scheme_id or not cleaned:
        return None, False

    if label_id is None:
        label_id = Call.objects.filter(species_id=scheme_id, short_name=cleaned).values_list("id", flat=True).first()

    existing = SegmentLabel.objects.filter(segment_id=segment_id, scheme_id=scheme_id).first()
    less_trusted = existing and LABEL_TRUST.get(provenance, 0) < LABEL_TRUST.get(existing.provenance, 0)
    if less_trusted and not overwrite_human:
        return existing, False

    defaults = {
        "label_id": label_id,
        "label_text": cleaned,
        "confidence": confidence,
        "provenance": provenance,
        "source_task_id": source_task_id,
        "source_result_id": source_result_id,
        "updated_by_id": updated_by_id,
    }
    obj, created = SegmentLabel.objects.update_or_create(
        segment_id=segment_id,
        scheme_id=scheme_id,
        defaults=defaults,
    )
    return obj, True
