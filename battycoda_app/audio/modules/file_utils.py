"""
Utility functions for file handling and caching in BattyCoda audio processing.
"""

import io
import logging
import os
import pickle
import tempfile
import traceback
from typing import NamedTuple

import numpy as np
import soundfile as sf
from django.conf import settings

from ..intervals import validate_audio_interval

# Configure logging
logger = logging.getLogger(__name__)


# =============================================================================
# Custom Exceptions
# =============================================================================


class AudioFileError(Exception):
    """Base exception for audio file operations."""

    pass


class PickleProcessingError(AudioFileError):
    """Raised when processing a pickle file fails."""

    pass


class AudioDurationError(AudioFileError):
    """Raised when getting audio duration fails."""

    pass


class AudioSplitError(AudioFileError):
    """Raised when splitting an audio file fails."""

    pass


# =============================================================================
# Restricted Pickle Unpickler for Security
# =============================================================================

# Allowlist of safe modules and their allowed classes
# This prevents arbitrary code execution from malicious pickle files
PICKLE_SAFE_MODULES = {
    "builtins": {
        "list",
        "dict",
        "tuple",
        "set",
        "frozenset",
        "str",
        "bytes",
        "bytearray",
        "int",
        "float",
        "complex",
        "bool",
        "type",  # Needed for None
        "slice",
        "range",
    },
    "numpy": {
        "ndarray",
        "dtype",
        "array",
        # Scalar types
        "float64",
        "float32",
        "float16",
        "int64",
        "int32",
        "int16",
        "int8",
        "uint64",
        "uint32",
        "uint16",
        "uint8",
        "bool_",
        "complex64",
        "complex128",
        # For dtype reconstruction
        "str_",
        "bytes_",
        "void",
        "object_",
    },
    "numpy.core.multiarray": {
        "_reconstruct",
        "scalar",
    },
    "numpy._core.multiarray": {
        "_reconstruct",
        "scalar",
    },
    "numpy.core.numeric": {
        "*",  # Allow all - needed for array operations
    },
    "numpy._core.numeric": {
        "*",
    },
    "collections": {
        "OrderedDict",
        "defaultdict",
        "deque",
    },
}


class RestrictedUnpickler(pickle.Unpickler):
    """
    A restricted unpickler that only allows loading safe types.

    This prevents arbitrary code execution from malicious pickle files by
    only allowing a predefined set of safe modules and classes.

    Security: This class is designed to prevent pickle-based RCE attacks
    (CWE-502: Deserialization of Untrusted Data).
    """

    def find_class(self, module, name):
        """
        Override find_class to restrict which classes can be instantiated.

        Only classes in the PICKLE_SAFE_MODULES allowlist are permitted.
        """
        # Check if module is in our allowlist
        if module in PICKLE_SAFE_MODULES:
            allowed_names = PICKLE_SAFE_MODULES[module]
            if "*" in allowed_names or name in allowed_names:
                # Module and class are allowed - use standard resolution
                return super().find_class(module, name)

        # Log the blocked attempt for security monitoring
        logger.warning(f"Blocked pickle load attempt: {module}.{name}")

        raise pickle.UnpicklingError(
            f"Restricted unpickler blocked loading '{module}.{name}'. "
            f"Only basic Python types and numpy arrays are allowed."
        )


def safe_pickle_load(file_obj):
    """
    Safely load a pickle file using the restricted unpickler.

    Args:
        file_obj: A file-like object containing pickle data

    Returns:
        The unpickled data

    Raises:
        pickle.UnpicklingError: If the pickle contains disallowed types
        Exception: For other unpickling errors
    """
    return RestrictedUnpickler(file_obj).load()


def safe_pickle_loads(data):
    """
    Safely load pickle data from bytes using the restricted unpickler.

    Args:
        data: Bytes containing pickle data

    Returns:
        The unpickled data

    Raises:
        pickle.UnpicklingError: If the pickle contains disallowed types
        Exception: For other unpickling errors
    """
    return RestrictedUnpickler(io.BytesIO(data)).load()


def appropriate_file(path, args, folder_only=False):
    """
    Generate an appropriate file path for storing processed audio or images.
    This is a cache path generation function to keep processed files organized.

    Args:
        path: Path to the original audio file
        args: Dict of arguments that affect the processing
        folder_only: If True, return only the folder path, not the file path

    Returns:
        str: Path where the processed file should be stored
    """
    # Clean path for cache file
    # Replace '/' with '_' to avoid nested directories beyond a certain point
    if "/" in path:
        parts = path.split("/")
        # Use the last two parts for directory structure to keep it simpler
        dir_path = "_".join(parts[-2:]) if len(parts) > 1 else parts[0]
    else:
        dir_path = path

    # Create a safe directory name (remove problematic characters)
    safe_dir = "".join(c if c.isalnum() or c in "_-." else "_" for c in dir_path)

    # Create a unique filename based on args
    args_string = "_".join([f"{k}={v}" for k, v in sorted(args.items()) if k != "hash"])

    # Set up the cache directory in the media folder
    cache_dir = os.path.join(settings.MEDIA_ROOT, "audio_cache", safe_dir)
    os.makedirs(cache_dir, exist_ok=True)

    if folder_only:
        return cache_dir

    # Add file extension based on args
    if args.get("overview") in ["1", "True", True]:
        ext = ".overview.png" if "contrast" in args else ".overview.wav"
    else:
        ext = ".normal.png" if "contrast" in args else ".normal.wav"

    # Add detail flag if present
    if args.get("detail") == "1":
        ext = ".detail.png"

    # Combine into final path
    filename = f"{args_string}{ext}"

    # Log the cache path for debugging
    logger.debug(f"Cache path for {path}: {os.path.join(cache_dir, filename)}")

    return os.path.join(cache_dir, filename)


def _to_float_list(data):
    """Convert numpy array or iterable to a list of floats."""
    if isinstance(data, np.ndarray):
        data = data.tolist()
    elif not isinstance(data, list):
        data = list(data)
    return [float(x) for x in data]


def _to_label_list(data, filename):
    """Convert the optional labels of a pickle file to stripped strings ("" means unlabeled)."""
    if isinstance(data, np.ndarray):
        data = data.tolist()
    if not isinstance(data, (list, tuple)):
        raise ValueError(f"Pickle file '{filename}': 'labels' must be a list with one label per segment.")

    labels = []
    for value in data:
        # Spreadsheet exports use NaN for empty cells.
        is_empty = value is None or (isinstance(value, float) and np.isnan(value))
        label = "" if is_empty else str(value).strip()
        if len(label) > MAX_LABEL_LENGTH:
            raise ValueError(f"Pickle file '{filename}': Labels can have at most {MAX_LABEL_LENGTH} characters.")
        labels.append(label)
    return labels


# Column size of SegmentLabel.label_text and Recording.source_recording
MAX_LABEL_LENGTH = 255


class PickleSegments(NamedTuple):
    """Contents of a pickle file. labels is None and source_recording is "" if the file has none."""

    onsets: list[float]
    offsets: list[float]
    labels: list[str] | None
    source_recording: str = ""


def process_pickle_file(pickle_file, max_duration=None):
    """Read only the onsets and offsets of a pickle file. See read_pickle_segments."""
    segments = read_pickle_segments(pickle_file, max_duration=max_duration)
    return segments.onsets, segments.offsets


def read_pickle_segments(pickle_file, max_duration=None):
    """Process a pickle file that contains onset and offset data, and optionally labels
    and the name of the original recording this clip was cut from.

    Args:
        pickle_file: A file-like object containing pickle-serialized data
        max_duration: Optional maximum duration in seconds. If provided, validates that
                     all segments are within recording bounds.

    Returns:
        PickleSegments: onsets and offsets as lists of floats, labels as a list of strings or None

    Raises:
        ValueError: If the pickle file format is not recognized, contains invalid data,
                   or has segments exceeding the recording duration
        Exception: For any other errors during processing
    """
    # Get the filename for error reporting
    filename = getattr(pickle_file, "name", "unknown")

    try:
        # Load the pickle file using restricted unpickler for security
        # This prevents arbitrary code execution from malicious pickle files
        try:
            pickle_data = safe_pickle_load(pickle_file)
        except Exception as e:
            raise ValueError(
                f"The file '{os.path.basename(filename)}' could not be read. "
                f"It may be corrupt or not a valid pickle file."
            ) from e

        # Extract onsets and offsets based on data format
        labels = None
        source_recording = ""
        if isinstance(pickle_data, dict):
            labels = pickle_data.get("labels")
            source_recording = pickle_data.get("source_recording")
            if source_recording is None:
                source_recording = ""
            if not isinstance(source_recording, str) or len(source_recording) > MAX_LABEL_LENGTH:
                raise ValueError(
                    f"Pickle file '{os.path.basename(filename)}': 'source_recording' must be one name "
                    f"of at most {MAX_LABEL_LENGTH} characters."
                )
            onsets = pickle_data.get("onsets", [])
            offsets = pickle_data.get("offsets", [])
        elif isinstance(pickle_data, list) and len(pickle_data) >= 2:
            # Assume first item is onsets, second is offsets
            onsets = pickle_data[0]
            offsets = pickle_data[1]
        elif isinstance(pickle_data, tuple) and len(pickle_data) >= 2:
            # Assume first item is onsets, second is offsets
            onsets = pickle_data[0]
            offsets = pickle_data[1]
        else:
            # Unrecognized format
            raise ValueError(
                f"Pickle file '{os.path.basename(filename)}' format not recognized. Expected a dictionary with 'onsets' and 'offsets' keys, or a list/tuple with at least 2 elements."
            )

        # Convert to lists of floats
        try:
            onsets = _to_float_list(onsets)
            offsets = _to_float_list(offsets)
        except (TypeError, ValueError, OverflowError) as exc:
            raise ValueError(
                f"Pickle file '{os.path.basename(filename)}' must contain numeric onset and offset lists."
            ) from exc

        # Validate data
        if len(onsets) == 0 or len(offsets) == 0:
            raise ValueError(
                f"Pickle file '{os.path.basename(filename)}' does not contain required onset and offset lists."
            )

        # Check if lists are the same length
        if len(onsets) != len(offsets):
            raise ValueError(
                f"In pickle file '{os.path.basename(filename)}': Onsets and offsets lists must have the same length."
            )

        if labels is not None:
            labels = _to_label_list(labels, os.path.basename(filename))
            if len(labels) != len(onsets):
                raise ValueError(
                    f"Pickle file '{os.path.basename(filename)}' has {len(labels)} labels for {len(onsets)} segments. "
                    f"'labels' must contain exactly one label per segment."
                )

        # Basic validity must also be checked when the caller has no duration yet.
        for i, (onset, offset) in enumerate(zip(onsets, offsets, strict=True)):
            try:
                validate_audio_interval(onset, offset, max_duration)
            except ValueError as e:
                raise ValueError(f"Pickle file '{os.path.basename(filename)}': Segment {i + 1}: {e}") from e

        return PickleSegments(onsets, offsets, labels, source_recording.strip())

    except ValueError:
        # Re-raise ValueError as-is (already has filename context)
        raise
    except Exception as e:
        # Wrap other exceptions with filename information
        logger.error(f"Error processing pickle file '{os.path.basename(filename)}': {str(e)}\n{traceback.format_exc()}")
        raise PickleProcessingError(f"Error processing pickle file '{os.path.basename(filename)}': {str(e)}") from e


def get_audio_duration(audio_file_path):
    """
    Get the duration of an audio file in seconds.

    Args:
        audio_file_path: Path to the audio file

    Returns:
        float: Duration in seconds

    Raises:
        AudioDurationError: If the file cannot be read
    """
    try:
        info = sf.info(audio_file_path)
        return info.duration
    except Exception as e:
        raise AudioDurationError(f"Error getting audio duration for '{audio_file_path}': {str(e)}") from e


def split_audio_file(audio_file_path, chunk_duration_seconds=60):
    """
    Split an audio file into chunks of specified duration.

    Args:
        audio_file_path: Path to the audio file to split
        chunk_duration_seconds: Duration of each chunk in seconds (default: 60)

    Returns:
        list: List of paths to the chunk files (temporary files that should be cleaned up by caller)

    Raises:
        AudioSplitError: If the file cannot be split
    """
    try:
        # Read the audio file
        data, samplerate = sf.read(audio_file_path)

        # Calculate total duration and number of chunks needed
        total_duration = len(data) / samplerate
        num_chunks = int(np.ceil(total_duration / chunk_duration_seconds))

        # Calculate samples per chunk
        samples_per_chunk = int(chunk_duration_seconds * samplerate)

        # Create temporary directory for chunks
        temp_dir = tempfile.mkdtemp()
        chunk_paths = []

        # Get the original filename for naming chunks
        original_name = os.path.splitext(os.path.basename(audio_file_path))[0]

        # Split into chunks
        for i in range(num_chunks):
            start_sample = i * samples_per_chunk
            end_sample = min((i + 1) * samples_per_chunk, len(data))

            # Extract chunk data
            if len(data.shape) > 1:
                # Multi-channel audio
                chunk_data = data[start_sample:end_sample, :]
            else:
                # Mono audio
                chunk_data = data[start_sample:end_sample]

            # Create chunk filename
            chunk_filename = f"{original_name}_chunk_{i + 1:03d}.wav"
            chunk_path = os.path.join(temp_dir, chunk_filename)

            # Write chunk to file
            sf.write(chunk_path, chunk_data, samplerate)
            chunk_paths.append(chunk_path)

            logger.info(f"Created chunk {i + 1}/{num_chunks}: {chunk_filename} ({len(chunk_data) / samplerate:.2f}s)")

        return chunk_paths

    except Exception as e:
        logger.error(f"Error splitting audio file '{audio_file_path}': {str(e)}")
        raise AudioSplitError(f"Error splitting audio file '{audio_file_path}': {str(e)}") from e
