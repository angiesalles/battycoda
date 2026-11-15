"""Audio preprocessing, standardization, sidecar metadata, and memmap streaming for 1D-CNN."""

import json
import logging
import math
import os
from collections import Counter, defaultdict
from dataclasses import dataclass
from fractions import Fraction

import numpy as np
import soundfile as sf
from django.conf import settings
from scipy.signal import resample_poly

from . import DEFAULT_PAD_QUANTILE, MAX_MAX_LEN, MIN_MAX_LEN

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class WaveformSampleRef:
    """Lightweight reference to a labeled or unlabeled audio segment on disk."""

    wav_path: str
    onset: float
    offset: float | None
    label: str
    group_key: str
    batch_id: int | None = None
    project_id: int | None = None
    task_id: int | None = None


def resolve_model_file_path(model_file: str) -> str:
    """Resolve a Classifier.model_file path across production and test MEDIA_ROOT overrides."""
    if not model_file:
        raise ValueError("Classifier has no model_file path configured.")

    if os.path.isabs(model_file) and os.path.exists(model_file):
        return model_file

    normalized = model_file.replace("\\", "/").lstrip("/")
    if normalized.startswith("media/"):
        rel_media = normalized[len("media/") :]
    else:
        rel_media = normalized

    media_candidate = os.path.join(str(settings.MEDIA_ROOT), rel_media)
    if os.path.exists(media_candidate):
        return media_candidate

    base_candidate = os.path.join(str(settings.BASE_DIR), model_file)
    if os.path.exists(base_candidate):
        return base_candidate

    return media_candidate


def get_sidecar_path(keras_path: str) -> str:
    """Return the JSON sidecar path paired with a .keras model file."""
    stem, _ = os.path.splitext(keras_path)
    return f"{stem}.json"


def save_sidecar_metadata(keras_path: str, metadata: dict) -> str:
    """Write preprocessing and class mapping metadata alongside a .keras file."""
    sidecar_path = get_sidecar_path(keras_path)
    with open(sidecar_path, "w", encoding="utf-8") as handle:
        json.dump(metadata, handle, indent=2, sort_keys=True)
    return sidecar_path


def load_sidecar_metadata(keras_path: str) -> dict:
    """Load and validate JSON sidecar metadata paired with a .keras model file."""
    sidecar_path = get_sidecar_path(keras_path)
    if not os.path.exists(sidecar_path):
        raise FileNotFoundError(f"CNN metadata sidecar file not found: {sidecar_path}")

    with open(sidecar_path, encoding="utf-8") as handle:
        data = json.load(handle)

    required_keys = ("target_sample_rate", "max_len", "class_names")
    for key in required_keys:
        if key not in data:
            raise ValueError(f"CNN sidecar metadata missing required field '{key}': {sidecar_path}")

    if not isinstance(data["class_names"], list) or len(data["class_names"]) < 2:
        raise ValueError("CNN sidecar metadata must define at least 2 class_names.")

    return data


def normalize_pad_quantile(pad_quantile: float | int | None) -> float:
    """Normalize quantile input (accepts either 0.50..1.0 or percentage 50..100)."""
    if pad_quantile is None:
        return DEFAULT_PAD_QUANTILE
    value = float(pad_quantile)
    if value > 1.0:
        value = value / 100.0
    return max(0.50, min(1.0, value))


def extract_mono_from_soundfile(sf_handle: sf.SoundFile, onset: float, offset: float | None) -> np.ndarray:
    """Read mono channel-0 float32 audio from an open SoundFile handle with zero-padding on OOB bounds."""
    sample_rate = sf_handle.samplerate
    total_frames = sf_handle.frames

    if offset is None:
        req_start = 0
        req_end = total_frames
    else:
        req_start = int(onset * sample_rate)
        req_end = int(offset * sample_rate)

    req_num_samples = req_end - req_start
    if req_num_samples <= 0:
        return np.zeros((0,), dtype=np.float32)

    valid_start = max(0, req_start)
    valid_end = min(total_frames, req_end)
    valid_num = valid_end - valid_start

    if valid_num <= 0:
        return np.zeros((req_num_samples,), dtype=np.float32)

    sf_handle.seek(valid_start)
    raw = sf_handle.read(valid_num, dtype="float32", always_2d=True)
    mono_valid = np.asarray(raw[:, 0], dtype=np.float32)

    if valid_start == req_start and valid_end == req_end:
        return mono_valid

    padded = np.zeros((req_num_samples,), dtype=np.float32)
    insert_pos = max(0, -req_start)
    padded[insert_pos : insert_pos + mono_valid.shape[0]] = mono_valid
    return padded


def standardize_waveform(
    mono_wave: np.ndarray,
    source_sample_rate: int,
    target_sample_rate: int,
    max_len: int,
    normalize_per_call: bool = True,
) -> np.ndarray:
    """Resample, optionally z-score per call, and pad/truncate to shape (max_len,) float32."""
    wave = np.asarray(mono_wave, dtype=np.float32).reshape(-1)

    if wave.size > 0 and int(source_sample_rate) != int(target_sample_rate):
        src_sr = int(source_sample_rate)
        tgt_sr = int(target_sample_rate)
        gcd = math.gcd(tgt_sr, src_sr)
        up = tgt_sr // gcd
        down = src_sr // gcd
        if max(up, down) > 1000:
            frac = Fraction(tgt_sr, src_sr).limit_denominator(1000)
            up, down = frac.numerator, frac.denominator
        wave = resample_poly(wave, up, down).astype(np.float32, copy=False)

    if wave.size > 0 and not np.all(np.isfinite(wave)):
        wave = np.nan_to_num(wave, nan=0.0, posinf=0.0, neginf=0.0)

    if normalize_per_call and wave.size > 0:
        mu = float(np.mean(wave))
        sigma = float(np.std(wave, ddof=1)) if wave.size > 1 else 0.0
        if sigma > 1e-7 and math.isfinite(sigma):
            wave = (wave - mu) / sigma
        else:
            wave = wave - mu

    out = np.zeros((int(max_len),), dtype=np.float32)
    if wave.size > 0:
        copy_len = min(int(max_len), wave.shape[0])
        out[:copy_len] = wave[:copy_len]
    return out


def scan_sample_metadata(
    samples: list[WaveformSampleRef],
    fixed_sample_rate: int | None = None,
    fixed_max_len: int | None = None,
    pad_quantile: float = DEFAULT_PAD_QUANTILE,
) -> tuple[list[WaveformSampleRef], int, int]:
    """Inspect WAV headers without loading audio to determine target_sample_rate and max_len.

    Returns:
        tuple: (valid_samples, target_sample_rate, max_len)
    """
    info_cache: dict[str, tuple[int, int] | None] = {}
    raw_entries: list[tuple[WaveformSampleRef, int, int]] = []

    for sample in samples:
        if sample.wav_path not in info_cache:
            if not sample.wav_path or not os.path.exists(sample.wav_path):
                info_cache[sample.wav_path] = None
            else:
                try:
                    info = sf.info(sample.wav_path)
                    if info.samplerate > 0 and info.frames > 0:
                        info_cache[sample.wav_path] = (int(info.samplerate), int(info.frames))
                    else:
                        info_cache[sample.wav_path] = None
                except Exception as exc:
                    logger.warning("Unable to inspect WAV header %s: %s", sample.wav_path, exc)
                    info_cache[sample.wav_path] = None

        cached = info_cache[sample.wav_path]
        if cached is None:
            continue

        sr, frames = cached
        if sample.offset is None:
            raw_len = frames
        else:
            raw_len = int(sample.offset * sr) - int(sample.onset * sr)

        if raw_len <= 0:
            continue

        raw_entries.append((sample, sr, raw_len))

    if not raw_entries:
        raise ValueError("No readable audio segments found in training data.")

    if fixed_sample_rate is not None and int(fixed_sample_rate) > 0:
        target_sr = int(fixed_sample_rate)
    else:
        sr_counts = Counter(sr for _, sr, _ in raw_entries)
        target_sr = sr_counts.most_common(1)[0][0]

    resampled_lengths = [max(1, int(round(raw_len * (target_sr / float(sr))))) for _, sr, raw_len in raw_entries]

    if fixed_max_len is not None and int(fixed_max_len) > 0:
        max_len = int(fixed_max_len)
    else:
        q = normalize_pad_quantile(pad_quantile)
        computed = int(math.ceil(float(np.quantile(resampled_lengths, q))))
        max_len = max(MIN_MAX_LEN, min(MAX_MAX_LEN, computed))

    valid_samples = [entry[0] for entry in raw_entries]
    return valid_samples, target_sr, max_len


def write_samples_to_memmap(
    samples: list[WaveformSampleRef],
    memmap_path: str,
    target_sample_rate: int,
    max_len: int,
    normalize_per_call: bool = True,
    progress_callback=None,
) -> tuple[str, int]:
    """Stream standardized waveforms directly to an on-disk float32 numpy memmap.

    Groups reads by WAV path so each recording file is opened only once while
    preserving the exact row ordering of `samples`.
    """
    n_samples = len(samples)
    if n_samples == 0:
        raise ValueError("Cannot create waveform memmap from empty sample list.")

    mm = np.memmap(memmap_path, dtype=np.float32, mode="w+", shape=(n_samples, int(max_len), 1))

    by_wav: dict[str, list[tuple[int, WaveformSampleRef]]] = defaultdict(list)
    for idx, sample in enumerate(samples):
        by_wav[sample.wav_path].append((idx, sample))

    processed = 0
    for wav_path, indexed_samples in by_wav.items():
        try:
            with sf.SoundFile(wav_path) as sf_handle:
                src_sr = int(sf_handle.samplerate)
                for dst_idx, sample in indexed_samples:
                    mono = extract_mono_from_soundfile(sf_handle, sample.onset, sample.offset)
                    standardized = standardize_waveform(
                        mono_wave=mono,
                        source_sample_rate=src_sr,
                        target_sample_rate=target_sample_rate,
                        max_len=max_len,
                        normalize_per_call=normalize_per_call,
                    )
                    mm[dst_idx, :, 0] = standardized
                    processed += 1
                    if progress_callback and processed % 25 == 0:
                        progress_callback(processed, n_samples)
        except Exception as exc:
            logger.warning("Failed reading audio segments from %s: %s", wav_path, exc)
            for dst_idx, _ in indexed_samples:
                mm[dst_idx, :, 0] = 0.0
                processed += 1

    mm.flush()
    del mm
    if progress_callback:
        progress_callback(n_samples, n_samples)

    return memmap_path, n_samples


def build_memmap_py_dataset(
    memmap_path: str,
    n_samples: int,
    max_len: int,
    labels_int: np.ndarray | None,
    num_classes: int,
    batch_size: int = 16,
    shuffle: bool = False,
    seed: int = 42,
):
    """Build a synchronous Keras 3 PyDataset backed by a read-only float32 memmap."""
    os.environ.setdefault("KERAS_BACKEND", "torch")
    import keras

    class MemmapWaveformDataset(keras.utils.PyDataset):
        def __init__(self):
            super().__init__(workers=1, use_multiprocessing=False)
            self._memmap_path = memmap_path
            self._shape = (int(n_samples), int(max_len), 1)
            self._mm = np.memmap(self._memmap_path, dtype=np.float32, mode="r", shape=self._shape)
            self._labels = np.asarray(labels_int, dtype=np.int64) if labels_int is not None else None
            self._num_classes = int(num_classes)
            self._batch_size = max(1, int(batch_size))
            self._shuffle = bool(shuffle)
            self._rng = np.random.default_rng(seed)
            self._indices = np.arange(int(n_samples), dtype=np.int64)
            if self._shuffle:
                self._rng.shuffle(self._indices)

        def __len__(self) -> int:
            return math.ceil(self._shape[0] / self._batch_size)

        def __getitem__(self, index: int):
            start = index * self._batch_size
            end = min(start + self._batch_size, self._shape[0])
            batch_idx = self._indices[start:end]
            x_batch = np.array(self._mm[batch_idx], dtype=np.float32, copy=True)

            if self._labels is None:
                return x_batch

            y_batch = np.zeros((len(batch_idx), self._num_classes), dtype=np.float32)
            y_batch[np.arange(len(batch_idx)), self._labels[batch_idx]] = 1.0
            return x_batch, y_batch

        def on_epoch_end(self):
            if self._shuffle:
                self._rng.shuffle(self._indices)

        def close(self):
            self._mm = None

    return MemmapWaveformDataset()
