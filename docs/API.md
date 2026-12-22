# BattyCoda API Documentation

## Overview
BattyCoda provides a simple, API key-based REST API designed for easy integration with R scripts and other programmatic clients. The API enables the complete classification workflow: upload recordings → segment → classify → create task batches → annotate.

## Authentication
- **Method**: API Key authentication via query parameter or POST data
- **Parameter**: `api_key`
- **Example**: `GET /simple-api/species/?api_key=your_key_here`

## Base URL
```
https://yourdomain.com/simple-api/
```

## Core Classification Workflow

The typical workflow for classification is:

1. **Upload a recording** (`POST /upload/`)
2. **Segment the recording** (`POST /recordings/{id}/segment/`)
3. **Run classification** (`POST /segmentations/{id}/classify/`)
4. **Check classification status** (`GET /classification-runs/`)
5. **Create task batch for review** (`POST /classification-runs/{id}/create-task-batch/`)
6. **Review and annotate tasks** (`GET /task-batches/{id}/tasks/`)

## Endpoints

### 1. User Management

#### Get User Info
```
GET /simple-api/user/?api_key={api_key}
```
Returns information about the current user.

#### Generate API Key
```
POST /simple-api/generate-key/?api_key={api_key}
```
Generates a new API key for the user (requires existing valid API key).

### 2. Data Listing

#### List Species / Label Schemes
```
GET /simple-api/species/?api_key={api_key}
GET /simple-api/label-schemes/?api_key={api_key}
```
Returns all label schemes (single-species call repertoires, multi-species ID sets, sex schemes, or custom schemes) available to the user's group. Both `/species/` and `/label-schemes/` return `species` and `label_schemes` arrays with `dimension`, `axis_label`, `subject_taxon`, and `labels` (`call_types`).
Optional parameters:
- `dimension`: Filter schemes by dimension (`call_type`, `species_id`, `sex`, `individual`, `behavior`, `syllable`, `custom`)

#### List Projects
```
GET /simple-api/projects/?api_key={api_key}
```
Returns all projects available to the user's group.

#### List Recordings
```
GET /simple-api/recordings/?api_key={api_key}
```
Optional parameters:
- `project_id`: Filter recordings by project

#### List Classifiers
```
GET /simple-api/classifiers/?api_key={api_key}
```
Returns all ML classifiers available to the user (e.g., Carollia, Efuscus models).

**Response:**
```json
{
  "success": true,
  "classifiers": [
    {
      "id": 1,
      "name": "LDA Carollia",
      "description": "Linear Discriminant Analysis classifier for Carollia perspicillata",
      "species_name": "Carollia perspicillata",
      "species_id": 1,
      "response_format": "full_probability"
    }
  ],
  "count": 1
}
```

### 3. File Upload

#### Upload Recording
```
POST /simple-api/upload/?api_key={api_key}
```
Uploads a new audio recording with optional pickle segmentation data.

**Required Parameters:**
- `name`: Recording name
- `wav_file`: WAV file upload

**Optional Parameters:**
- `species_id` (or `label_scheme_id`): Label Scheme / Species ID (omit for unknown or multi-species field recordings; sets `recording_scope="unknown_or_mixed"`)
- `subject_taxon`: Optional known taxonomic subject string
- `project_id`: Project ID
- `description`: Recording description
- `location`: Recording location
- `recorded_date`: Date recorded (YYYY-MM-DD format)
- `pickle_file`: Pickle file containing segmentation data (onsets/offsets, optional labels; see [Pickle Labels](#pickle-labels))

**Response:**
```json
{
  "success": true,
  "recording": {
    "id": 123,
    "name": "my_recording.wav",
    "duration": 45.2,
    "species_name": "Carollia perspicillata",
    "project_name": "Demo Project",
    "created_at": "2025-07-06T14:20:30Z"
  },
  "segmentation": {
    "id": 456,
    "name": "API Upload Segmentation",
    "segments_count": 23,
    "labels_imported": 23,
    "label_warning": "",
    "created_at": "2025-07-06T14:20:30Z"
  }
}
```

Note: If `pickle_file` is provided, a segmentation will be automatically created with the segments from the pickle file.

#### Upload Pickle Segmentation to Existing Recording
```
POST /simple-api/recordings/{recording_id}/upload-pickle/?api_key={api_key}
```
Uploads pickle segmentation data to an existing recording.

**Required Parameters:**
- `pickle_file`: Pickle file containing segmentation data (onsets/offsets, optional labels; see [Pickle Labels](#pickle-labels))

**Optional Parameters:**
- `name`: Custom segmentation name (default: "API Pickle Upload")

**Response:**
```json
{
  "success": true,
  "recording": {
    "id": 123,
    "name": "my_recording.wav"
  },
  "segmentation": {
    "id": 457,
    "name": "API Pickle Upload", 
    "segments_count": 23,
    "labels_imported": 23,
    "label_warning": "",
    "created_at": "2025-07-06T14:20:30Z"
  }
}
```

#### Pickle Labels

A pickle dictionary can include a `labels` list next to `onsets` and `offsets`, with exactly one entry per segment (`""` or `None` for unlabeled segments):

```python
{"onsets": [0.1, 0.5], "offsets": [0.3, 0.7], "labels": ["DC", "CC"]}
```

Labels are saved as `SegmentLabel` entries (`provenance="imported"`) in the recording's label scheme (`species_id`). `labels_imported` counts them. `label_warning` lists labels that are not in the scheme (saved as text only), or says that the recording has no label scheme (labels not saved). A `labels` list of the wrong length is an error.

If the WAV file is a clip cut from a longer recording, the dictionary can also include `source_recording`, the name of that recording (one string per file). 1D-CNN training with a split by recording then keeps all clips of one original recording on the same side of the train/test split.

### 4. Classification Workflow

#### Start Classification
```
POST /simple-api/segmentations/{segmentation_id}/classify/?api_key={api_key}
```
Starts classification on a specific segmentation.

**Required Parameters:**
- `classifier_id`: ID of classifier to use

**Optional Parameters:**
- `name`: Custom name for the classification run
- `filter_scheme_id`: Restrict classification to segments with an applied `SegmentLabel` in this upstream scheme (cascaded classification)
- `filter_label`: Restrict to segments matching this label text (or comma-separated list) in `filter_scheme_id`
- `filter_min_confidence`: Minimum `SegmentLabel` confidence (`0`–`1`) for cascaded subset filtering

**Response:**
```json
{
  "success": true,
  "message": "Classification started using LDA Carollia",
  "classification_run": {
    "id": 1,
    "name": "LDA Carollia_on_recording_20250706_1420",
    "status": "queued",
    "classifier_name": "LDA Carollia",
    "recording_name": "my_recording.wav",
    "task_id": "task-uuid",
    "created_at": "2025-07-06T14:20:30Z"
  }
}
```

#### List Classification Runs
```
GET /simple-api/classification-runs/?api_key={api_key}
```
Lists classification runs and their status.

**Optional Parameters:**
- `recording_id`: Filter by recording ID
- `project_id`: Filter by project ID

**Response:**
```json
{
  "success": true,
  "classification_runs": [
    {
      "id": 1,
      "name": "LDA Carollia_on_recording_20250706_1420",
      "status": "completed",
      "progress": 100,
      "classifier_name": "LDA Carollia",
      "classifier_id": 1,
      "recording_name": "my_recording.wav",
      "recording_id": 123,
      "segmentation_id": 456,
      "segmentation_name": "Default Segmentation",
      "project_name": "Demo Project",
      "project_id": 1,
      "species_name": "Carollia perspicillata",
      "species_id": 1,
      "created_at": "2025-07-06T14:20:30Z",
      "created_by": "username",
      "error_message": null,
      "result_summary": {
        "echolocation calls": 45,
        "distress calls": 3,
        "noise": 12
      }
    }
  ],
  "count": 1
}
```

#### Apply Classification Results to Segment Labels
```
POST /simple-api/classification-runs/{run_id}/apply-results/?api_key={api_key}
```
Explicitly resolves top predictions from a completed `ClassificationRun` into canonical `SegmentLabel` records (`provenance="ml_run"`) for the run's target `LabelScheme`. Existing human annotations (`provenance="human_task"`) and imported labels (`provenance="imported"`) are never overwritten.

**Optional Parameters:**
- `confidence_threshold`: Minimum top-label probability (`0`–`1`, default `0.0`) required to apply a prediction
- `segment_id`: Apply to a single segment ID only

#### Get Multi-Axis Segment Labels for a Recording
```
GET /simple-api/recordings/{recording_id}/segment-labels/?api_key={api_key}
```
Returns all segments in a recording together with their resolved `SegmentLabel` entries across every `LabelScheme` (`scheme_id`, `scheme_name`, `dimension`, `axis_label`, `label`, `confidence`, `provenance`).

#### Export Wide Multi-Axis Segments CSV for a Project
```
GET /simple-api/projects/{project_id}/export-segments/?api_key={api_key}
```
Streams a wide CSV (`text/csv`) with one row per segment and dynamic `<Axis>`, `<Axis> Confidence`, and `<Axis> Source` columns across every `LabelScheme` present on the project's segments.

#### Create Task Batch
```
POST /simple-api/classification-runs/{run_id}/create-task-batch/?api_key={api_key}
```
Creates a task batch from completed classification for manual review.

**Required Parameters:**
- `name`: Task batch name

**Optional Parameters:**
- `description`: Task batch description
- `confidence_threshold`: Only include calls with confidence below this threshold (0-1)

**Response:**
```json
{
  "success": true,
  "message": "Task batch created successfully",
  "task_batch": {
    "id": 1,
    "name": "Review Carollia Classifications",
    "description": "Manual review of low-confidence calls",
    "species_name": "Carollia perspicillata",
    "total_tasks": 23,
    "created_at": "2025-07-06T14:25:30Z"
  }
}
```

### 5. Task Management

#### List Task Batches
```
GET /simple-api/task-batches/?api_key={api_key}
```
Lists existing task batches.

**Optional Parameters:**
- `project_id`: Filter by project

#### List Tasks in Batch
```
GET /simple-api/task-batches/{batch_id}/tasks/?api_key={api_key}
```
Lists tasks in a batch for annotation.

**Optional Parameters:**
- `call_type`: Filter by call type
- `limit`: Number of tasks per page (default: 50)
- `offset`: Pagination offset

**Response:**
```json
{
  "success": true,
  "task_batch": {
    "id": 1,
    "name": "Review Carollia Classifications",
    "species_name": "Carollia perspicillata",
    "available_call_types": ["echolocation calls", "distress calls", "noise"]
  },
  "tasks": [
    {
      "id": 1,
      "onset": 1.25,
      "offset": 1.8,
      "label": null,
      "classification_result": "echolocation calls",
      "confidence": 0.73,
      "is_done": false,
      "status": "pending"
    }
  ],
  "pagination": {
    "total": 23,
    "limit": 50,
    "offset": 0,
    "has_next": false,
    "has_previous": false
  }
}
```

### 6. Segmentation

#### Start Segmentation
```
POST /simple-api/recordings/{recording_id}/segment/?api_key={api_key}
```
Starts automatic segmentation of a recording.

**Optional Parameters:**
- `algorithm_id`: ID of segmentation algorithm (uses default if not specified)
- `min_duration_ms`: Minimum duration in milliseconds (default: 10)
- `smooth_window`: Smoothing window size (default: 3)
- `threshold_factor`: Threshold factor 0-10 (default: 0.5)

**Response:**
```json
{
  "success": true,
  "message": "Segmentation started using Default Segmentation",
  "segmentation": {
    "id": 456,
    "name": "Default Segmentation",
    "algorithm_name": "Default Segmentation",
    "task_id": "task-uuid",
    "status": "in_progress",
    "created_at": "2025-07-06T14:20:30Z"
  }
}
```

#### List Segmentation Algorithms
```
GET /simple-api/algorithms/?api_key={api_key}
```
Returns available segmentation algorithms.

**Response:**
```json
{
  "success": true,
  "algorithms": [
    {
      "id": 1,
      "name": "Default Segmentation",
      "description": "Standard bat call segmentation",
      "algorithm_type": "threshold",
      "default_min_duration_ms": 10,
      "default_smooth_window": 3,
      "default_threshold_factor": 0.5
    }
  ],
  "count": 1
}
```

## Error Responses

All endpoints return consistent error responses:

```json
{
  "success": false,
  "error": "Error message"
}
```

**Common HTTP Status Codes:**
- `200`: Success
- `400`: Bad Request (missing parameters)
- `401`: Unauthorized (invalid/missing API key)
- `404`: Not Found (resource doesn't exist)
- `500`: Internal Server Error

## Usage Examples

### R Script Example
```r
library(httr)
library(jsonlite)

api_key <- "your_api_key_here"
base_url <- "https://yourdomain.com/simple-api"

# List species
response <- GET(paste0(base_url, "/species/"), 
               query = list(api_key = api_key))
species_data <- content(response, "parsed")

# Upload a file
upload_response <- POST(paste0(base_url, "/upload/"),
                       body = list(
                         api_key = api_key,
                         file = upload_file("recording.wav"),
                         project_id = 1
                       ),
                       encode = "multipart")
```

### Python Example
```python
import requests

api_key = "your_api_key_here"
base_url = "https://yourdomain.com/simple-api"

# List recordings
response = requests.get(f"{base_url}/recordings/", 
                       params={"api_key": api_key})
recordings = response.json()

# Upload file
with open("recording.wav", "rb") as f:
    response = requests.post(f"{base_url}/upload/",
                           data={"api_key": api_key, "project_id": 1},
                           files={"file": f})
```

## Getting an API Key

1. Log into the BattyCoda web interface
2. Go to Profile → Account Settings  
3. Click "Generate API Key"
4. Copy and securely store your key

## Rate Limits

Currently no rate limits are enforced, but reasonable usage is expected.

---

This API is specifically designed to be simple and easy to use from R scripts and other automated tools, avoiding the complexity of OAuth or session-based authentication.