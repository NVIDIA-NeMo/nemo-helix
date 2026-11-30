# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""A small speech server that NeMo Helix calls as a model provider.

It serves NeMo ASR checkpoints (Parakeet, Canary, ...) behind the OpenAI-style routes Helix already speaks, so the
improvement loop scores and compares models through the Inference Gateway like any other model:

    GET  /v1/models
    POST /v1/chat/completions   a message with an audio part, ``audio_url`` (a ``data:`` URL, which is what the
                                gateway produces from a ``fileset://`` URL) or ``input_audio`` (base64). The reply's
                                content is the transcript.
    POST /v1/audio/speech       {"model": ..., "input": text, "voice": speaker index, "language": "en"} -> a 16 kHz
                                mono WAV. Served by a Magpie TTS checkpoint (``--tts``), one voice per baked speaker.
    POST /admin/models          {"name": ..., "path": ...} loads another checkpoint (a ``.nemo`` file or a NeMo
                                pretrained name) while the server runs. The loop uses this to register a freshly
                                trained candidate.

The server binds 127.0.0.1 only. All GPU work runs on one dedicated thread, in order: NeMo's CUDA-graph decoding is not
safe to drive from a new thread per request. If the GPU reports a sticky error (an illegal memory access, a device-side
assert), the process exits at once instead of answering every later request with a failure, so a supervisor, or you, can
restart it. Run it in an environment with NeMo:

    python speech_service.py --port 8092 --asr parakeet=nvidia/parakeet-tdt-0.6b-v2 \\
        --tts magpie=nvidia/magpie_tts_multilingual_357m
"""

from __future__ import annotations

import argparse
import base64
import io
import json
import logging
import os
import tempfile
import time
import uuid
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

logger = logging.getLogger("speech_service")

SAMPLE_RATE = 16_000
MAX_BODY_BYTES = 256 * 1024 * 1024


STICKY_CUDA_ERRORS = ("illegal memory access", "device-side assert", "unspecified launch failure", "CUDA error")


def is_sticky_cuda_error(exc: BaseException) -> bool:
    """A GPU error after which the CUDA context cannot be trusted. Running out of memory is recoverable, so it is not."""
    text = str(exc)
    return "out of memory" not in text and any(marker in text for marker in STICKY_CUDA_ERRORS)


class GpuWorker:
    """Runs all GPU work on one thread, in order, and ends the process if the GPU context is corrupted."""

    def __init__(self, on_fatal: Callable[[], None] | None = None) -> None:
        self._pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="gpu")
        self._on_fatal = on_fatal or (lambda: os._exit(70))

    def run(self, fn: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
        try:
            return self._pool.submit(fn, *args, **kwargs).result()
        except Exception as exc:
            if is_sticky_cuda_error(exc):
                logger.critical("the GPU context is corrupted (%s); exiting so the service can be restarted", exc)
                self._on_fatal()
            raise


def disable_cuda_graph_decoding(model: Any) -> None:
    """Turn off NeMo's CUDA-graph greedy decoding for ``model``.

    With it on, using one model after a second had been loaded into the same process ended in "illegal memory access",
    which corrupts the GPU context for every model. Decoding without graphs is slower and safe, and this service
    transcribes one clip at a time anyway.
    """
    from omegaconf import open_dict

    decoding = model.cfg.get("decoding") if getattr(model, "cfg", None) is not None else None
    if decoding is None or decoding.get("greedy") is None:
        return
    with open_dict(decoding):
        decoding.greedy.use_cuda_graph_decoder = False
    model.change_decoding_strategy(decoding)


class AsrModels:
    """The loaded ASR checkpoints by name. Transcription is serialized, so results do not depend on batching."""

    def __init__(self, gpu: GpuWorker) -> None:
        self._models: dict[str, Any] = {}
        self._gpu = gpu

    def names(self) -> list[str]:
        return sorted(self._models)

    def load(self, name: str, source: str) -> None:
        self._gpu.run(self._load, name, source)

    def _load(self, name: str, source: str) -> None:
        import nemo.collections.asr as nemo_asr

        path = Path(source).expanduser()
        if path.suffix == ".nemo":
            if not path.is_file():
                raise FileNotFoundError(f"checkpoint not found: {source}")
            model = nemo_asr.models.ASRModel.restore_from(str(path))
        else:
            model = nemo_asr.models.ASRModel.from_pretrained(source)
        model = model.eval().cuda()
        disable_cuda_graph_decoding(model)
        self._models[name] = model
        logger.info("loaded ASR model %s from %s", name, source)

    def transcribe(self, name: str, wav_path: str) -> str:
        model = self._models.get(name)
        if model is None:
            raise KeyError(name)
        result = self._gpu.run(lambda: model.transcribe([wav_path], batch_size=1, verbose=False))
        if isinstance(result, tuple):  # some models return (best, all)
            result = result[0]
        first = result[0]
        return str(getattr(first, "text", first))


class TtsModels:
    """The loaded Magpie TTS checkpoints by name. Each has a fixed set of baked speakers (voices)."""

    def __init__(self, gpu: GpuWorker) -> None:
        self._models: dict[str, Any] = {}
        self._gpu = gpu

    def names(self) -> dict[str, int]:
        """Model name to its number of speakers."""
        return {name: int(model.num_baked_speakers) for name, model in sorted(self._models.items())}

    def load(self, name: str, source: str) -> None:
        self._gpu.run(self._load, name, source)

    def _load(self, name: str, source: str) -> None:
        from nemo.collections.tts.models import MagpieTTSModel

        path = Path(source).expanduser()
        if path.suffix == ".nemo":
            model = MagpieTTSModel.restore_from(str(path))
        else:
            model = MagpieTTSModel.from_pretrained(source)
        model = model.eval().cuda()
        if not model.has_baked_context_embedding:
            raise ValueError(f"{source} has no baked speakers, which this service needs to pick a voice by index")
        self._models[name] = model
        logger.info("loaded TTS model %s from %s with %d speakers", name, source, model.num_baked_speakers)

    def synthesize(self, name: str, text: str, speaker: int, language: str) -> bytes:
        """A 16 kHz mono PCM WAV of ``text`` in the voice of ``speaker``."""
        import numpy as np
        import soundfile as sf
        import soxr

        model = self._models.get(name)
        if model is None:
            raise KeyError(name)
        if not 0 <= speaker < model.num_baked_speakers:
            raise ValueError(f"voice must be between 0 and {model.num_baked_speakers - 1}")
        audio, lengths = self._gpu.run(
            lambda: model.do_tts(text, language=language, apply_TN=False, speaker_index=speaker)
        )
        samples = audio[0, : int(lengths[0])].float().cpu().numpy()
        if samples.size == 0:
            raise ValueError("the model produced no audio for this text")
        if int(model.output_sample_rate) != SAMPLE_RATE:
            samples = soxr.resample(samples, int(model.output_sample_rate), SAMPLE_RATE)
        buffer = io.BytesIO()
        sf.write(buffer, np.clip(samples, -1.0, 1.0).astype("float32"), SAMPLE_RATE, format="WAV", subtype="PCM_16")
        return buffer.getvalue()


def decode_audio(url_or_b64: str, *, is_base64: bool) -> bytes:
    """The bytes of a ``data:`` URL or of a raw base64 string. Remote URLs are refused: Helix inlines files first."""
    if is_base64:
        return base64.b64decode(url_or_b64)
    if not url_or_b64.startswith("data:") or ";base64," not in url_or_b64:
        raise ValueError("audio_url must be a base64 data: URL (the gateway inlines fileset:// URLs into one)")
    return base64.b64decode(url_or_b64.partition(";base64,")[2])


def audio_part_bytes(messages: list[dict[str, Any]]) -> bytes:
    """The audio of the last message that has an audio part."""
    for message in reversed(messages):
        content = message.get("content")
        if not isinstance(content, list):
            continue
        for part in content:
            if part.get("type") == "audio_url":
                return decode_audio(part["audio_url"]["url"], is_base64=False)
            if part.get("type") == "input_audio":
                return decode_audio(part["input_audio"]["data"], is_base64=True)
    raise ValueError("no audio_url or input_audio part in the messages")


def to_wav_16k_mono(data: bytes, path: Path) -> None:
    """Write any decodable audio as 16 kHz mono PCM WAV, the input the ASR models expect."""
    import numpy as np
    import soundfile as sf
    import soxr

    samples, rate = sf.read(io.BytesIO(data), dtype="float32", always_2d=True)
    mono = samples.mean(axis=1)
    if rate != SAMPLE_RATE:
        mono = soxr.resample(mono, rate, SAMPLE_RATE)
    sf.write(str(path), np.asarray(mono, dtype="float32"), SAMPLE_RATE, subtype="PCM_16")


def chat_completion(model: str, text: str) -> dict[str, Any]:
    return {
        "id": f"chatcmpl-{uuid.uuid4().hex[:24]}",
        "object": "chat.completion",
        "created": int(time.time()),
        "model": model,
        "choices": [{"index": 0, "message": {"role": "assistant", "content": text}, "finish_reason": "stop"}],
    }


def make_handler(asr: AsrModels, tts: TtsModels) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt: str, *args: Any) -> None:
            logger.info("%s " + fmt, self.address_string(), *args)

        def _json(self, code: int, body: dict[str, Any]) -> None:
            payload = json.dumps(body).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def _read_json(self) -> dict[str, Any]:
            length = int(self.headers.get("Content-Length", "0"))
            if not 0 < length <= MAX_BODY_BYTES:
                raise ValueError(f"body must be 1..{MAX_BODY_BYTES} bytes")
            body = json.loads(self.rfile.read(length))
            if not isinstance(body, dict):
                raise ValueError("body must be a JSON object")
            return body

        def do_GET(self) -> None:
            if self.path.split("?")[0] in ("/v1/models", "/models"):
                data = [{"id": n, "object": "model", "owned_by": "speech-service"} for n in asr.names()]
                data += [
                    {"id": n, "object": "model", "owned_by": "speech-service", "speakers": count}
                    for n, count in tts.names().items()
                ]
                return self._json(200, {"object": "list", "data": data})
            self._json(404, {"error": {"message": "not found"}})

        def do_POST(self) -> None:
            route = self.path.split("?")[0]
            try:
                if route in ("/v1/chat/completions", "/chat/completions"):
                    return self._chat()
                if route in ("/v1/audio/speech", "/audio/speech"):
                    return self._speech()
                if route == "/admin/models":
                    return self._admin_load()
                self._json(404, {"error": {"message": "not found"}})
            except KeyError as exc:
                self._json(404, {"error": {"message": f"unknown model {exc}"}})
            except (ValueError, FileNotFoundError) as exc:
                self._json(400, {"error": {"message": str(exc)}})
            except Exception as exc:  # report the failure to the caller, keep serving
                logger.exception("request failed")
                self._json(500, {"error": {"message": f"{type(exc).__name__}: {exc}"}})

        def _chat(self) -> None:
            body = self._read_json()
            model = str(body.get("model", ""))
            messages = body.get("messages")
            if not isinstance(messages, list):
                raise ValueError("messages must be a list")
            if model not in asr.names():
                raise KeyError(model)
            audio = audio_part_bytes(messages)
            with tempfile.TemporaryDirectory() as tmp:
                wav = Path(tmp) / "clip.wav"
                to_wav_16k_mono(audio, wav)
                text = asr.transcribe(model, str(wav))
            self._json(200, chat_completion(model, text))

        def _speech(self) -> None:
            body = self._read_json()
            text, model = body.get("input"), str(body.get("model", ""))
            if not isinstance(text, str) or not text.strip():
                raise ValueError("input must be a non-empty string")
            try:
                speaker = int(body.get("voice", 0))
            except (TypeError, ValueError):
                raise ValueError("voice must be a speaker index, e.g. 0") from None
            wav = tts.synthesize(model, text, speaker, str(body.get("language", "en")))
            self.send_response(200)
            self.send_header("Content-Type", "audio/wav")
            self.send_header("Content-Length", str(len(wav)))
            self.end_headers()
            self.wfile.write(wav)

        def _admin_load(self) -> None:
            body = self._read_json()
            name, path = body.get("name"), body.get("path")
            if not isinstance(name, str) or not name or not isinstance(path, str) or not path:
                raise ValueError("name and path are required strings")
            asr.load(name, path)
            self._json(200, {"loaded": name, "models": asr.names()})

    return Handler


def parse_asr(values: list[str]) -> list[tuple[str, str]]:
    pairs = []
    for value in values:
        name, sep, source = value.partition("=")
        if not sep or not name or not source:
            raise argparse.ArgumentTypeError(f"--asr expects NAME=CHECKPOINT, got {value!r}")
        pairs.append((name, source))
    return pairs


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--port", type=int, default=8092)
    parser.add_argument("--asr", action="append", default=[], metavar="NAME=CHECKPOINT", help="repeatable")
    parser.add_argument("--tts", action="append", default=[], metavar="NAME=CHECKPOINT", help="repeatable")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    gpu = GpuWorker()
    asr, tts = AsrModels(gpu), TtsModels(gpu)
    for name, source in parse_asr(args.asr):
        asr.load(name, source)
    for name, source in parse_asr(args.tts):
        tts.load(name, source)
    server = ThreadingHTTPServer(("127.0.0.1", args.port), make_handler(asr, tts))
    logger.info("serving ASR %s and TTS %s on 127.0.0.1:%d", asr.names(), list(tts.names()), args.port)
    server.serve_forever()


if __name__ == "__main__":
    main()
