"""Keras 3 + PyTorch CPU 1D-CNN model builders, presets, inspection, and transfer learning.

IMPORTANT: Keep all `keras` and `torch` imports inside functions so Celery's
MainProcess never initializes OpenMP/PyTorch threadpools prior to `fork()`.
"""

import gc
import os

_TORCH_CONFIGURED = False


def configure_keras_runtime():
    """Lazy-import Keras 3 and CPU PyTorch and cap intra-op thread count for t3.large safety."""
    global _TORCH_CONFIGURED
    os.environ.setdefault("KERAS_BACKEND", "torch")

    import keras
    import torch

    if not _TORCH_CONFIGURED:
        num_threads = max(1, int(os.environ.get("CNN_TORCH_THREADS", "2")))
        torch.set_num_threads(num_threads)
        _TORCH_CONFIGURED = True

    return keras, torch


def clear_keras_memory():
    """Release Keras graph state and run Python GC after training or inference."""
    os.environ.setdefault("KERAS_BACKEND", "torch")
    try:
        import keras

        keras.backend.clear_session()
    except Exception:
        pass
    gc.collect()


def build_cnn_model(
    architecture: str,
    max_len: int,
    num_classes: int,
    dropout: float = 0.0,
    learning_rate: float = 1e-3,
):
    """Build and compile one of Raven's 1D-CNN presets (`cnn_2layer` or `cnn_3layer_gru`).

    Uses `padding="same"` on all Conv1D layers and adaptive pool clamping so short
    vocalization clips never fail with zero/negative temporal dimensions.
    """
    keras, _ = configure_keras_runtime()

    preset = (architecture or "cnn_2layer").strip().lower()
    if preset not in ("cnn_2layer", "cnn_3layer_gru"):
        raise ValueError(f"Unsupported CNN architecture preset: {architecture}")

    cur_len = int(max_len)
    if cur_len < 16:
        raise ValueError(f"max_len must be at least 16 samples (got {max_len}).")
    if int(num_classes) < 2:
        raise ValueError(f"num_classes must be at least 2 (got {num_classes}).")

    wave_input = keras.Input(shape=(cur_len, 1), name="wave_input")

    # Block 1: Conv1D(8, 16, gelu) -> MaxPool1D(8)
    x = keras.layers.Conv1D(8, 16, activation="gelu", padding="same", name="conv1d_1")(wave_input)
    pool_1 = min(8, max(1, cur_len))
    if pool_1 > 1:
        x = keras.layers.MaxPooling1D(pool_size=pool_1, name="maxpool_1")(x)
        cur_len = cur_len // pool_1

    # Block 2: Conv1D(16, 32, gelu) -> MaxPool1D(8)
    x = keras.layers.Conv1D(16, 32, activation="gelu", padding="same", name="conv1d_2")(x)
    pool_2 = min(8, max(1, cur_len))
    if pool_2 > 1:
        x = keras.layers.MaxPooling1D(pool_size=pool_2, name="maxpool_2")(x)
        cur_len = cur_len // pool_2

    if preset == "cnn_3layer_gru":
        # Block 3: Conv1D(32, 64, gelu) -> MaxPool1D(8) -> GRU(32)
        x = keras.layers.Conv1D(32, 64, activation="gelu", padding="same", name="conv1d_3")(x)
        pool_3 = min(8, max(1, cur_len))
        if pool_3 > 1:
            x = keras.layers.MaxPooling1D(pool_size=pool_3, name="maxpool_3")(x)
            cur_len = cur_len // pool_3
        wave_branch = keras.layers.GRU(32, name="wave_gru")(x)
    else:
        # GlobalMaxPooling1D branch
        wave_branch = keras.layers.GlobalMaxPooling1D(name="wave_global_maxpool")(x)

    x = keras.layers.Dense(32, activation="gelu", name="dense_features")(wave_branch)
    if dropout and float(dropout) > 0.0:
        x = keras.layers.Dropout(min(0.8, max(0.0, float(dropout))), name="head_dropout")(x)

    outputs = keras.layers.Dense(int(num_classes), activation="softmax", name="call_probs")(x)
    model = keras.Model(inputs=wave_input, outputs=outputs, name=preset)

    compile_cnn_model(model, learning_rate=learning_rate)
    return model


def compile_cnn_model(model, learning_rate: float = 1e-3):
    """Compile a Keras CNN model with Adam and categorical cross-entropy."""
    keras, _ = configure_keras_runtime()
    model.compile(
        optimizer=keras.optimizers.Adam(learning_rate=float(learning_rate)),
        loss="categorical_crossentropy",
        metrics=["accuracy"],
    )
    return model


def _unique_layer_name(existing_names: set[str], base_name: str) -> str:
    if base_name not in existing_names:
        return base_name
    idx = 2
    while f"{base_name}_{idx}" in existing_names:
        idx += 1
    return f"{base_name}_{idx}"


def build_finetuned_model(
    base_keras_path: str,
    num_classes: int,
    dropout: float = 0.0,
) -> tuple[object, list[str]]:
    """Load an existing `.keras` model, strip its classification head, and attach a new softmax head.

    Supports models saved by BattyCoda as well as external R `keras3` models (including
    single-branch `layer_concatenate(list(wave_branch))` Functional topologies).

    Returns:
        tuple: (reheaded_model, new_head_layer_names)
    """
    keras, _ = configure_keras_runtime()

    if not os.path.exists(base_keras_path):
        raise FileNotFoundError(f"Base CNN model file not found: {base_keras_path}")
    if int(num_classes) < 2:
        raise ValueError(f"num_classes must be at least 2 (got {num_classes}).")

    base_model = keras.saving.load_model(base_keras_path, compile=False, safe_mode=True)

    if len(base_model.inputs) != 1 or len(base_model.outputs) != 1:
        raise ValueError("Fine-tuning requires a single-input, single-output waveform .keras model.")

    in_shape = tuple(base_model.inputs[0].shape)
    if len(in_shape) != 3 or in_shape[1] is None or int(in_shape[2]) != 1:
        raise ValueError(f"Expected 3D waveform input shape (None, max_len, 1), got {in_shape}.")

    if len(base_model.layers) < 3:
        raise ValueError("Base CNN model has too few layers to strip classification head.")

    existing_names = {layer.name for layer in base_model.layers}
    dropout_name = _unique_layer_name(existing_names, "finetune_dropout")
    probs_name = _unique_layer_name(existing_names | {dropout_name}, "finetune_call_probs")
    new_head_names: list[str] = []

    if isinstance(base_model, keras.Sequential):
        backbone_layers = list(base_model.layers[:-1])
        if backbone_layers and isinstance(backbone_layers[-1], keras.layers.Dropout):
            backbone_layers = backbone_layers[:-1]
        inp = keras.Input(shape=(int(in_shape[1]), 1), name="wave_input")
        feat = inp
        for layer in backbone_layers:
            feat = layer(feat)
        model_inputs = inp
    else:
        last_layer = base_model.layers[-1]
        feat = last_layer.input
        if isinstance(feat, (list, tuple)):
            feat = feat[0]
        if len(base_model.layers) >= 2 and isinstance(base_model.layers[-2], keras.layers.Dropout):
            prev_layer = base_model.layers[-2]
            if prev_layer.output is feat:
                feat = prev_layer.input
                if isinstance(feat, (list, tuple)):
                    feat = feat[0]
        model_inputs = base_model.inputs[0]

    x = feat
    if dropout and float(dropout) > 0.0:
        x = keras.layers.Dropout(min(0.8, max(0.0, float(dropout))), name=dropout_name)(x)
        new_head_names.append(dropout_name)

    new_outputs = keras.layers.Dense(int(num_classes), activation="softmax", name=probs_name)(x)
    new_head_names.append(probs_name)

    reheaded = keras.Model(inputs=model_inputs, outputs=new_outputs, name="finetuned_cnn")
    return reheaded, new_head_names


def set_backbone_trainable(model, new_head_layer_names: list[str], trainable: bool):
    """Toggle `trainable` on all layers except the newly attached classification head."""
    head_set = set(new_head_layer_names)
    for layer in model.layers:
        if layer.name in head_set:
            layer.trainable = True
        else:
            layer.trainable = bool(trainable)


def inspect_keras_model_file(keras_path: str) -> dict:
    """Safely load and validate an external `.keras` archive, returning shape metadata."""
    keras, _ = configure_keras_runtime()
    try:
        model = keras.saving.load_model(keras_path, compile=False, safe_mode=True)
        if len(model.inputs) != 1 or len(model.outputs) != 1:
            raise ValueError(
                f"Expected a single-input, single-output model; got {len(model.inputs)} inputs and {len(model.outputs)} outputs."
            )

        in_shape = tuple(model.inputs[0].shape)
        out_shape = tuple(model.outputs[0].shape)

        if len(in_shape) != 3 or in_shape[1] is None or int(in_shape[1]) < 16 or int(in_shape[2]) != 1:
            raise ValueError(f"Invalid input shape {in_shape}. Expected (None, max_len, 1) with max_len >= 16.")
        if len(out_shape) != 2 or out_shape[1] is None or int(out_shape[1]) < 2:
            raise ValueError(f"Invalid output shape {out_shape}. Expected (None, num_classes) with num_classes >= 2.")

        if int(in_shape[1]) > 250000:
            raise ValueError(f"Model max_len ({in_shape[1]}) exceeds the 250,000-sample server safety limit.")

        return {
            "max_len": int(in_shape[1]),
            "num_classes": int(out_shape[1]),
            "model_name": str(model.name),
            "layer_count": len(model.layers),
        }
    finally:
        clear_keras_memory()


def predict_memmap_probabilities(model, memmap_path: str, n_samples: int, max_len: int, batch_size: int = 64):
    """Run memory-bounded batched forward inference (`torch.no_grad()`) on a memmap array."""
    import numpy as np

    keras, torch = configure_keras_runtime()

    mm = np.memmap(memmap_path, dtype=np.float32, mode="r", shape=(int(n_samples), int(max_len), 1))
    probs_list = []

    try:
        with torch.no_grad():
            for start in range(0, int(n_samples), int(batch_size)):
                end = min(start + int(batch_size), int(n_samples))
                batch_x = np.array(mm[start:end], dtype=np.float32, copy=True)
                out = model(batch_x, training=False)
                probs_list.append(np.asarray(keras.ops.convert_to_numpy(out), dtype=np.float32))
    finally:
        del mm

    if not probs_list:
        return np.zeros((0, 0), dtype=np.float32)
    return np.concatenate(probs_list, axis=0)
