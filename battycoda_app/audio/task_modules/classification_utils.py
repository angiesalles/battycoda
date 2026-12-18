"""
Classification utility functions for BattyCoda.

Shared utilities for classification and training tasks including R server communication.
"""

import logging

import requests

logger = logging.getLogger(__name__)

# Centralized configuration
R_SERVER_URL = "http://localhost:8001"

# The built-in classifier that gives every label the same probability. It does no
# real work, so its runs are started immediately instead of waiting in the queue.
DUMMY_CLASSIFIER_NAME = "Dummy Classifier"


def is_dummy_classifier(classifier):
    """Return True if runs of this classifier go to the dummy (equal-probability) task."""
    return bool(classifier) and not classifier.is_cnn and classifier.name == DUMMY_CLASSIFIER_NAME


class RServerTimeout(Exception):
    """Raised when an R server request times out.

    Signals that the R server may still be processing the request, so callers
    must NOT delete the training temp directory out from under it.
    """

# ---------------------------------------------------------------
# Common Utility Functions
# ---------------------------------------------------------------


def update_classification_run_status(classification_run, status, message=None, progress=None):
    """Update a classification run's status and related fields."""
    update_fields = []
    if status:
        classification_run.status = status
        update_fields.append("status")
    if message:
        classification_run.error_message = message
        update_fields.append("error_message")
    if progress is not None:
        classification_run.progress = progress
        update_fields.append("progress")
    classification_run.save(update_fields=update_fields)

    return classification_run


def check_r_server_connection(service_url=R_SERVER_URL):
    """Check if the R server is available."""
    try:
        ping_response = requests.get(f"{service_url}/ping", timeout=5)
        if ping_response.status_code == 200:
            return True, None
        return False, f"Classifier service unavailable. Status: {ping_response.status_code}"
    except requests.RequestException as e:
        return False, f"Cannot connect to classifier service: {str(e)}"


def get_call_types(species):
    """Get all label options (Call objects) for a LabelScheme / Species."""
    from ...models.organization import Call

    if not species:
        return None, "No target label scheme configured for this classification run"

    calls = Call.objects.filter(species=species)
    if not calls:
        return None, f"No labels found in scheme '{species.name}'"
    return calls, None


def get_segments(recording, segmentation=None, segment_filter=None):
    """Get segments for a recording or segmentation, optionally restricted by a SegmentLabel filter."""
    from django.db import models

    from ...models import Segment
    from ...models.classification import SegmentLabel

    if segmentation:
        segments = Segment.objects.filter(segmentation=segmentation)
    else:
        segments = Segment.objects.filter(recording=recording)

    if not segments.exists():
        return None, "No segments found in recording"

    if segment_filter and isinstance(segment_filter, dict):
        filter_scheme_id = segment_filter.get("filter_scheme_id")
        include_labels = segment_filter.get("include_labels") or []
        min_confidence = segment_filter.get("min_confidence")

        if filter_scheme_id:
            sl_qs = SegmentLabel.objects.filter(scheme_id=int(filter_scheme_id))
            if include_labels:
                if isinstance(include_labels, str):
                    include_labels = [x.strip() for x in include_labels.split(",") if x.strip()]
                sl_qs = sl_qs.filter(label_text__in=include_labels)
            if min_confidence is not None:
                sl_qs = sl_qs.filter(
                    models.Q(provenance="human_task") | models.Q(confidence__gte=float(min_confidence))
                )
            segments = segments.filter(id__in=sl_qs.values_list("segment_id", flat=True))
            if not segments.exists():
                return (
                    None,
                    "No segments matched the selected label filter "
                    "(apply results or complete review tasks on the upstream run first)",
                )

    return segments, None


def create_equal_probabilities(detection_result, calls):
    """Create equal probability records for all calls."""
    from ...models.classification import CallProbability

    equal_prob = 1.0 / len(calls)
    for call in calls:
        CallProbability.objects.create(classification_result=detection_result, call=call, probability=equal_prob)


def process_classification_result(classifier, result, prediction_data, calls):
    """Process the response from the classifier service and create probability records."""
    from ...models.classification import CallProbability

    if classifier.response_format == "highest_only":
        # For highest-only algorithm type
        if "call_type" in prediction_data and "confidence" in prediction_data:
            predicted_call_name = prediction_data["call_type"]
            confidence = float(prediction_data["confidence"]) / 100.0  # Convert percentage to 0-1

            # Ensure confidence is within valid range
            confidence = max(0.0, min(1.0, confidence))

            # Find the call by name
            matching_calls = [call for call in calls if call.short_name == predicted_call_name]

            if matching_calls:
                predicted_call = matching_calls[0]

                # Create probability record for predicted call
                CallProbability.objects.create(
                    classification_result=result, call=predicted_call, probability=confidence
                )

                # Create zero probability records for all other calls
                for call in calls:
                    if call.short_name != predicted_call_name:
                        CallProbability.objects.create(classification_result=result, call=call, probability=0.0)
            else:
                # Call not found - create even probabilities
                create_equal_probabilities(result, calls)
        else:
            # Missing required fields - create equal probabilities
            create_equal_probabilities(result, calls)

    else:
        # For full probability distribution algorithm type
        if "all_probabilities" in prediction_data:
            all_probs = prediction_data["all_probabilities"]

            for call in calls:
                # Try to get probability for this call
                if call.short_name in all_probs:
                    # Convert from percentage to 0-1 range
                    prob_value = float(all_probs[call.short_name]) / 100.0
                else:
                    # Not found in probabilities, use low value
                    prob_value = 0.01

                # Ensure probability is within valid range
                prob_value = max(0.0, min(1.0, float(prob_value)))

                # Create probability record
                CallProbability.objects.create(classification_result=result, call=call, probability=prob_value)
        else:
            # Missing probabilities - create equal probabilities
            create_equal_probabilities(result, calls)


# ---------------------------------------------------------------
# R Server Training Functions
# ---------------------------------------------------------------


def unwrap_list(value):
    """
    Unwrap single-element lists from R server responses.

    R server sometimes returns values wrapped in lists (e.g., ["success"] instead of "success").
    This function extracts the first element if value is a non-empty list.

    Args:
        value: Any value, potentially a list

    Returns:
        The unwrapped value, or original value if not a list
    """
    if isinstance(value, list) and len(value) > 0:
        return value[0]
    return value


def send_training_request(algorithm_type, train_params):
    """
    Send training request to R server.

    Args:
        algorithm_type: "knn" or "lda"
        train_params: Dictionary of training parameters

    Returns:
        tuple: (success, result_or_error)
            - On success: (True, response_json)
            - On failure: (False, error_message)
    """
    if algorithm_type.lower() == "lda":
        endpoint = f"{R_SERVER_URL}/train/lda"
    else:
        endpoint = f"{R_SERVER_URL}/train/knn"

    logger.debug(f"Using {algorithm_type.upper()} training endpoint: {endpoint}")
    logger.debug(f"Training parameters: {train_params}")

    try:
        response = requests.post(endpoint, data=train_params, timeout=14400)

        if response.status_code != 200:
            error_msg = f"R server training failed. Status: {response.status_code}, Response: {response.text}"
            return False, error_msg

        logger.debug(f"Raw training response text: {response.text[:200]}...")
        return True, response.json()

    except requests.exceptions.Timeout as e:
        # The R server may still be running this job; do not let callers delete
        # its temp directory. Surfaced via RServerTimeout so the task can skip
        # cleanup of the in-use data folder.
        raise RServerTimeout(f"R server training request timed out: {e}") from e
    except Exception as e:
        return False, f"Error communicating with R server: {str(e)}"


def process_training_response(train_result):
    """
    Process and validate training response from R server.

    Args:
        train_result: JSON response from R server

    Returns:
        tuple: (success, data_or_error)
            - On success: (True, {"accuracy": float, "classes": list})
            - On failure: (False, error_message)
    """
    status_value = train_result.get("status")
    is_success = status_value == "success" or (
        isinstance(status_value, list) and len(status_value) > 0 and status_value[0] == "success"
    )

    if not is_success:
        error_msg = f"R server training error: {train_result.get('message', 'Unknown error')}"
        return False, error_msg

    # Extract and validate accuracy
    accuracy = unwrap_list(train_result.get("accuracy", 0))
    if not isinstance(accuracy, (int, float)):
        try:
            accuracy = float(accuracy)
        except (ValueError, TypeError):
            accuracy = 0

    # Extract and validate classes
    classes = train_result.get("classes", [])
    if not isinstance(classes, list):
        classes = []

    return True, {"accuracy": accuracy, "classes": classes}


# No explicit imports of Celery tasks here to avoid circular imports
# The tasks will be discovered by Celery automatically
