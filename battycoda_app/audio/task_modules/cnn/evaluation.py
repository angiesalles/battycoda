"""Test-set evaluation metrics and confusion matrix formatting for 1D-CNN training."""

import csv
import io

import numpy as np


def compute_evaluation_metrics(
    y_pred_probs: np.ndarray,
    y_true: np.ndarray,
    class_names: list[str],
    thresholds: tuple[float, ...] = (0.25, 0.50, 0.75),
) -> dict:
    """Compute Raven's test-set evaluation suite.

    Includes:
    - Top-1 accuracy (%)
    - Top-2 accuracy (%)
    - Coverage (%) and accuracy (%) at max-probability thresholds (>0.25, >0.50, >0.75)
    - Confusion matrix (rows = Prediction, columns = Reference/Actual, matching R caret::confusionMatrix)
    """
    probs = np.asarray(y_pred_probs, dtype=np.float32)
    true_idx = np.asarray(y_true, dtype=np.int64).reshape(-1)
    num_classes = len(class_names)
    n_test = int(true_idx.shape[0])

    if n_test == 0 or probs.shape[0] == 0:
        return {
            "test_count": 0,
            "test_accuracy_pct": 0.0,
            "top2_accuracy_pct": None,
            "show_top2": num_classes >= 3,
            "thresholds": [],
            "confusion_matrix": {
                "labels": list(class_names),
                "orientation": "rows_predicted_cols_actual",
                "matrix": [[0 for _ in range(num_classes)] for _ in range(num_classes)],
            },
        }

    pred_idx = np.argmax(probs, axis=1)
    max_probs = np.max(probs, axis=1)

    top1_acc_pct = round(float(np.mean(pred_idx == true_idx) * 100.0), 2)

    k = min(2, num_classes)
    top_k_indices = np.argsort(probs, axis=1)[:, -k:]
    top2_hits = [bool(true_idx[i] in top_k_indices[i]) for i in range(n_test)]
    top2_acc_pct = round(float(np.mean(top2_hits) * 100.0), 2) if num_classes >= 2 else None

    threshold_rows = []
    for thresh in thresholds:
        mask = max_probs > float(thresh)
        retained = int(np.sum(mask))
        coverage_pct = round(float(np.mean(mask) * 100.0), 2)
        if retained > 0:
            thresh_acc_pct = round(float(np.mean(pred_idx[mask] == true_idx[mask]) * 100.0), 2)
        else:
            thresh_acc_pct = None
        threshold_rows.append(
            {
                "threshold": float(thresh),
                "retained_count": retained,
                "total_count": n_test,
                "coverage_pct": coverage_pct,
                "accuracy_pct": thresh_acc_pct,
            }
        )

    # Rows = Prediction (0..C-1), Cols = Reference/Actual (0..C-1), matching Raven's R confusion_matrix.csv
    matrix = [[0 for _ in range(num_classes)] for _ in range(num_classes)]
    for p_i, t_i in zip(pred_idx.tolist(), true_idx.tolist(), strict=False):
        if 0 <= p_i < num_classes and 0 <= t_i < num_classes:
            matrix[p_i][t_i] += 1

    return {
        "test_count": n_test,
        "test_accuracy_pct": top1_acc_pct,
        "top2_accuracy_pct": top2_acc_pct,
        "show_top2": num_classes >= 3,
        "thresholds": threshold_rows,
        "confusion_matrix": {
            "labels": list(class_names),
            "orientation": "rows_predicted_cols_actual",
            "matrix": matrix,
        },
    }


def format_confusion_matrix_csv(confusion_matrix_data: dict) -> str:
    """Format confusion matrix dict into CSV matching Raven's `confusion_matrix.csv` layout."""
    labels = confusion_matrix_data.get("labels") or []
    matrix = confusion_matrix_data.get("matrix") or []

    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(["Prediction", *labels])
    for idx, label in enumerate(labels):
        row_counts = matrix[idx] if idx < len(matrix) else [0] * len(labels)
        writer.writerow([label, *row_counts])
    return buf.getvalue()
