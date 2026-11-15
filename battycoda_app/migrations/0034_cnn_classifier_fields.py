# Generated for BattyCoda 1D-CNN Classifier (v1)

import django.db.models.deletion
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("battycoda_app", "0002_userprofile_spectrogram_colormap"),
    ]

    operations = [
        migrations.AddField(
            model_name="classifier",
            name="base_classifier",
            field=models.ForeignKey(
                blank=True,
                help_text="Base CNN classifier that was fine-tuned to create this classifier",
                null=True,
                on_delete=django.db.models.deletion.SET_NULL,
                related_name="finetuned_classifiers",
                to="battycoda_app.classifier",
            ),
        ),
        migrations.AddField(
            model_name="classifiertrainingjob",
            name="metrics",
            field=models.JSONField(
                blank=True,
                help_text="Evaluation metrics from training (accuracy, top-2, thresholds, confusion matrix)",
                null=True,
            ),
        ),
    ]
