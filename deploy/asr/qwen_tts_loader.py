"""Decoder-only FP16 loading for the pinned MLX Audio CustomVoice runtime.

Keep the talker's downloaded 4-bit weights unchanged. The preset-voice worker
does not accept reference audio, so its codec never needs an audio encoder.
The adaptation is confined to this short-lived, single-threaded worker; no
installed package or model file is modified.
"""
import json
from dataclasses import replace
from pathlib import Path


def load_preset_model(model_path: Path, *, low_memory: bool = True):
    config = json.loads((model_path / "config.json").read_text())
    if config.get("tts_model_type") != "custom_voice":
        raise ValueError("The preset-voice worker requires a Qwen3-TTS CustomVoice checkpoint")

    import mlx.core as mx
    from mlx_audio.tts.models.qwen3_tts import qwen3_tts as implementation
    from mlx_audio.tts.utils import load_model

    original = implementation.Qwen3TTSSpeechTokenizer

    class DecoderOnlyFp16(original):
        def __init__(self, codec_config):
            # Remove the encoder before constructing modules or evaluating any
            # checkpoint tensors, rather than loading then discarding it.
            super().__init__(replace(codec_config, encoder_config=None))

        def load_weights(self, weights, **kwargs):
            decoder = [(key, value.astype(mx.float16)
                        if mx.issubdtype(value.dtype, mx.floating) else value)
                       for key, value in weights if key.startswith("decoder.")]
            if not decoder:
                raise ValueError("No speech decoder weights found")
            # This instance contains only the decoder. Missing or incompatible
            # decoder weights must fail instead of synthesizing with random ones.
            kwargs["strict"] = True
            return super().load_weights(decoder, **kwargs)

    try:
        if low_memory:
            implementation.Qwen3TTSSpeechTokenizer = DecoderOnlyFp16
        model = load_model(model_path=str(model_path))
    finally:
        implementation.Qwen3TTSSpeechTokenizer = original

    if model.speech_tokenizer is None or model.tokenizer is None:
        raise RuntimeError("Qwen3-TTS tokenizer did not load")
    if low_memory and model.speech_tokenizer.has_encoder:
        raise RuntimeError("Decoder-only Qwen3-TTS initialization failed")
    return model
