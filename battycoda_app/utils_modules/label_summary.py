"""Overview of which labels a set of segments has, for display on detail pages."""

from django.db.models import Count


def summarize_labels(segment_labels):
    """Group a SegmentLabel queryset into one entry per label scheme, most frequent labels first."""
    rows = (
        segment_labels.order_by()
        .values("scheme_id", "scheme__name", "scheme__axis_label", "label_text")
        .annotate(count=Count("id"))
        .order_by("scheme__name", "scheme_id", "-count", "label_text")
    )
    schemes = {}
    for row in rows:
        scheme = schemes.setdefault(
            row["scheme_id"],
            {"name": row["scheme__name"], "axis_label": row["scheme__axis_label"], "total": 0, "labels": []},
        )
        scheme["total"] += row["count"]
        scheme["labels"].append({"text": row["label_text"], "count": row["count"]})
    return list(schemes.values())
