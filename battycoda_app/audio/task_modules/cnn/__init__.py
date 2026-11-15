"""Native Python 1D-CNN waveform classification and training package for BattyCoda.

IMPORTANT: Never import `keras` or `torch` at module top level in this package.
Celery's prefork MainProcess imports task modules during autodiscovery; spawning
OpenMP/PyTorch threads before `fork()` causes worker startup hangs. Always lazy-import
deep learning libraries inside task/helper functions.
"""

CNN_CLASSIFICATION_TASK = "battycoda_app.audio.task_modules.cnn.predictor.run_cnn_classification"

CNN_ARCHITECTURE_CHOICES = (
    ("cnn_2layer", "2-Layer CNN + GlobalMaxPool (Fast, Compact)"),
    ("cnn_3layer_gru", "3-Layer CNN + GRU (Temporal Sequence Modeling)"),
)

CNN_SPLIT_MODE_CHOICES = (
    ("recording_grouped", "Grouped by Recording (80/20, Prevents Recording Leakage)"),
    ("explicit_split", "Explicit Train vs. Held-Out Test Batches"),
    ("stratified_random", "Stratified Random (80/20 Call-Level)"),
)

DEFAULT_PAD_QUANTILE = 0.98
MIN_MAX_LEN = 512
MAX_MAX_LEN = 50000
SIDECAR_SCHEMA_VERSION = 1
