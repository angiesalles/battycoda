"""
URL patterns for simple API endpoints.
These use API key authentication and are designed for easy R and Python script access.
"""

from django.urls import path

from .simple_api.classification_views import (
    simple_apply_classification_results,
    simple_classification_runs_list,
    simple_classifiers_list,
    simple_start_classification,
)
from .simple_api.data_views import (
    simple_export_project_segments,
    simple_projects_list,
    simple_recording_segment_labels,
    simple_recordings_list,
    simple_species_list,
)
from .simple_api.pickle_upload import upload_pickle_segmentation
from .simple_api.recording_upload import upload_recording
from .simple_api.segmentation_views import simple_segmentation_algorithms, simple_start_segmentation
from .simple_api.task_views import simple_create_task_batch, simple_task_batch_tasks, simple_task_batches_list
from .simple_api.user_views import simple_generate_api_key, simple_user_info

app_name = "simple_api"

urlpatterns = [
    # Data & Label Scheme listing endpoints
    path("species/", simple_species_list, name="species_list"),
    path("label-schemes/", simple_species_list, name="label_schemes_list"),
    path("projects/", simple_projects_list, name="projects_list"),
    path("projects/<int:project_id>/export-segments/", simple_export_project_segments, name="export_project_segments"),
    path("recordings/", simple_recordings_list, name="recordings_list"),
    path(
        "recordings/<int:recording_id>/segment-labels/",
        simple_recording_segment_labels,
        name="recording_segment_labels",
    ),
    # Upload endpoints
    path("upload/", upload_recording, name="upload_recording"),
    path("recordings/<int:recording_id>/upload-pickle/", upload_pickle_segmentation, name="upload_pickle"),
    # Segmentation endpoints
    path("recordings/<int:recording_id>/segment/", simple_start_segmentation, name="start_segmentation"),
    path("algorithms/", simple_segmentation_algorithms, name="segmentation_algorithms"),
    # Core Classification API endpoints
    path("classifiers/", simple_classifiers_list, name="classifiers_list"),
    path("segmentations/<int:segmentation_id>/classify/", simple_start_classification, name="start_classification"),
    path("classification-runs/", simple_classification_runs_list, name="classification_runs_list"),
    path(
        "classification-runs/<int:run_id>/apply-results/",
        simple_apply_classification_results,
        name="apply_classification_results",
    ),
    path("classification-runs/<int:run_id>/create-task-batch/", simple_create_task_batch, name="create_task_batch"),
    path("task-batches/", simple_task_batches_list, name="task_batches_list"),
    path("task-batches/<int:batch_id>/tasks/", simple_task_batch_tasks, name="task_batch_tasks"),
    # User info and API key management
    path("user/", simple_user_info, name="user_info"),
    path("generate-key/", simple_generate_api_key, name="generate_api_key"),
]
