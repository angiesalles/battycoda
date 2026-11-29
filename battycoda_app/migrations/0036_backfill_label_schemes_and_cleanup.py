"""Backfill LabelScheme metadata, ClassificationRun.label_scheme, SegmentLabel, and prune unused Saccopteryx clones."""

from django.db import migrations
from django.db.models import Exists, OuterRef, Subquery


def forwards_backfill(apps, schema_editor):
    Species = apps.get_model("battycoda_app", "Species")
    Call = apps.get_model("battycoda_app", "Call")
    Recording = apps.get_model("battycoda_app", "Recording")
    Classifier = apps.get_model("battycoda_app", "Classifier")
    ClassificationRun = apps.get_model("battycoda_app", "ClassificationRun")
    CallProbability = apps.get_model("battycoda_app", "CallProbability")
    Task = apps.get_model("battycoda_app", "Task")
    TaskBatch = apps.get_model("battycoda_app", "TaskBatch")
    ClusteringRun = apps.get_model("battycoda_app", "ClusteringRun")
    ClusterCallMapping = apps.get_model("battycoda_app", "ClusterCallMapping")
    SegmentLabel = apps.get_model("battycoda_app", "SegmentLabel")

    # 1. Enrich known Rousettus & Eptesicus schemes losslessly
    Species.objects.filter(name="Rousettus aegyptiacus").update(
        subject_taxon="Rousettus aegyptiacus",
        axis_label="Syllable",
    )
    Species.objects.filter(name__in=["Rousettus-Call Level", "Rousettus_Jiwon"]).update(
        dimension="behavior",
        axis_label="Behavioral Call",
        subject_taxon="Rousettus aegyptiacus",
    )
    Species.objects.filter(name__in=["Eptesicus fuscus", "Big Brown Bats"]).update(
        subject_taxon="Eptesicus fuscus",
    )

    # Populate subject_taxon on remaining call_type schemes where empty
    for sp in Species.objects.filter(dimension="call_type", subject_taxon=""):
        sp.subject_taxon = sp.name
        sp.save(update_fields=["subject_taxon"])

    # 2. Promote Saccopteryx bilineata to a single system-wide scheme if Group clones exist
    sacc_name = "Saccopteryx bilineata"
    has_any_sacc = Species.objects.filter(name=sacc_name).exists()
    if has_any_sacc and not Species.objects.filter(name=sacc_name, is_system=True).exists():
        template_clone = Species.objects.filter(name=sacc_name).order_by("id").first()
        sys_sacc = Species.objects.create(
            name=sacc_name,
            dimension="call_type",
            axis_label="Call Type",
            subject_taxon=sacc_name,
            description=template_clone.description if template_clone else "",
            image=template_clone.image if (template_clone and template_clone.image) else None,
            group=None,
            created_by=None,
            is_system=True,
        )
        sacc_calls = [
            "Pup isolation call",
            "Maternal directive call",
            "Echolocation",
            "Bark",
            "Chatter",
            "Screech",
            "Whistle",
            "Courtship song",
            "Territorial song",
        ]
        for short_name in sacc_calls:
            Call.objects.get_or_create(species=sys_sacc, short_name=short_name)

    # Prune ONLY zero-dependency group clones of Saccopteryx bilineata
    unused_clones = (
        Species.objects.filter(name=sacc_name, is_system=False)
        .annotate(
            has_rec=Exists(Recording.objects.filter(species_id=OuterRef("pk"))),
            has_task=Exists(Task.objects.filter(species_id=OuterRef("pk"))),
            has_batch=Exists(TaskBatch.objects.filter(species_id=OuterRef("pk"))),
            has_clf=Exists(Classifier.objects.filter(species_id=OuterRef("pk"))),
            has_crun=Exists(ClusteringRun.objects.filter(species_id=OuterRef("pk"))),
            has_run=Exists(ClassificationRun.objects.filter(label_scheme_id=OuterRef("pk"))),
            has_sl=Exists(SegmentLabel.objects.filter(scheme_id=OuterRef("pk"))),
            has_prob=Exists(CallProbability.objects.filter(call__species_id=OuterRef("pk"))),
            has_cmap=Exists(ClusterCallMapping.objects.filter(call__species_id=OuterRef("pk"))),
        )
        .filter(
            has_rec=False,
            has_task=False,
            has_batch=False,
            has_clf=False,
            has_crun=False,
            has_run=False,
            has_sl=False,
            has_prob=False,
            has_cmap=False,
        )
    )
    unused_clones.delete()

    # 3. Backfill Recording.subject_taxon where species is set and subject_taxon is blank
    species_taxon_sq = Species.objects.filter(pk=OuterRef("species_id")).values("subject_taxon")[:1]
    Recording.objects.filter(species_id__isnull=False, subject_taxon="").update(
        subject_taxon=Subquery(species_taxon_sq)
    )

    # 4. Backfill Classifier.expected_taxon from species.subject_taxon where set
    clf_taxon_sq = Species.objects.filter(pk=OuterRef("species_id")).values("subject_taxon")[:1]
    Classifier.objects.filter(species_id__isnull=False, expected_taxon="").update(
        expected_taxon=Subquery(clf_taxon_sq)
    )

    # 5. Backfill ClassificationRun.label_scheme_id from classifier.species_id or recording.species_id
    clf_scheme_sq = Classifier.objects.filter(pk=OuterRef("classifier_id")).values("species_id")[:1]
    ClassificationRun.objects.filter(
        label_scheme_id__isnull=True,
        classifier__species_id__isnull=False,
    ).update(label_scheme_id=Subquery(clf_scheme_sq))

    for run in ClassificationRun.objects.filter(
        label_scheme_id__isnull=True,
        segmentation__recording__species_id__isnull=False,
    ).select_related("segmentation__recording"):
        run.label_scheme_id = run.segmentation.recording.species_id
        run.save(update_fields=["label_scheme_id"])

    # 6. Backfill SegmentLabel from completed human Tasks in bounded batches
    call_lookup: dict[tuple[int, str], int] = {
        (sp_id, sname): cid for cid, sp_id, sname in Call.objects.values_list("id", "species_id", "short_name")
    }

    completed_tasks = (
        Task.objects.filter(
            is_done=True,
            source_segment_id__isnull=False,
            species_id__isnull=False,
        )
        .exclude(label="")
        .order_by("-annotated_at", "-id")
        .values_list("id", "source_segment_id", "species_id", "label", "annotated_by_id", "created_by_id")
    )

    seen_pairs: set[tuple[int, int]] = set()
    batch_rows = []
    for task_id, seg_id, sp_id, raw_label, ann_by_id, created_by_id in completed_tasks.iterator(chunk_size=2000):
        cleaned = (raw_label or "").strip()
        if not cleaned:
            continue
        pair = (seg_id, sp_id)
        if pair in seen_pairs:
            continue
        seen_pairs.add(pair)
        batch_rows.append(
            SegmentLabel(
                segment_id=seg_id,
                scheme_id=sp_id,
                label_id=call_lookup.get((sp_id, cleaned)),
                label_text=cleaned,
                confidence=1.0,
                provenance="human_task",
                source_task_id=task_id,
                updated_by_id=ann_by_id or created_by_id,
            )
        )
        if len(batch_rows) >= 2000:
            SegmentLabel.objects.bulk_create(batch_rows, batch_size=2000, ignore_conflicts=True)
            batch_rows.clear()

    if batch_rows:
        SegmentLabel.objects.bulk_create(batch_rows, batch_size=2000, ignore_conflicts=True)


def reverse_noop(apps, schema_editor):
    pass


class Migration(migrations.Migration):
    dependencies = [
        ("battycoda_app", "0035_flexible_label_schemes"),
    ]

    operations = [
        migrations.RunPython(forwards_backfill, reverse_noop),
    ]
