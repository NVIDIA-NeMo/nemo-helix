# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""The speech service: its GPU worker, and its routes with fake models behind a real HTTP server."""

from __future__ import annotations

import base64
import importlib.util
import io
import json
import sys
import threading
import urllib.error
import urllib.request
import wave
from http.server import ThreadingHTTPServer
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

EXAMPLE = Path(__file__).resolve().parents[1] / "examples/asr_improvement_loop"


def _load(name: str) -> ModuleType:
    # No bytecode: a `__pycache__` beside the example would be uploaded with it.
    writes_bytecode, sys.dont_write_bytecode = sys.dont_write_bytecode, True
    try:
        spec = importlib.util.spec_from_file_location(name, EXAMPLE / f"{name}.py")
        assert spec is not None and spec.loader is not None
        module = importlib.util.module_from_spec(spec)
        sys.modules[name] = module
        spec.loader.exec_module(module)
    finally:
        sys.dont_write_bytecode = writes_bytecode
    return module


service = _load("speech_service")


def _wav(seconds: float = 0.5, rate: int = 16_000) -> bytes:
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as clip:
        clip.setnchannels(1)
        clip.setsampwidth(2)
        clip.setframerate(rate)
        clip.writeframes(b"\x00\x00" * int(rate * seconds))
    return buffer.getvalue()


def _data_url(data: bytes) -> str:
    return "data:audio/wav;base64," + base64.b64encode(data).decode()


def test_all_gpu_work_runs_on_one_thread_in_order():
    worker = service.GpuWorker(on_fatal=lambda: None)

    threads = {worker.run(lambda: threading.current_thread().name) for _ in range(5)}
    results = []
    callers = [threading.Thread(target=lambda i=i: results.append(worker.run(lambda: i))) for i in range(4)]
    for caller in callers:
        caller.start()
    for caller in callers:
        caller.join()

    assert len(threads) == 1 and next(iter(threads)).startswith("gpu")
    assert sorted(results) == [0, 1, 2, 3]


@pytest.mark.parametrize(
    "message",
    [
        "CUDA error: an illegal memory access was encountered",
        "CUDA error: device-side assert triggered",
        "an unspecified launch failure occurred",
    ],
)
def test_a_sticky_gpu_error_ends_the_process_and_is_still_raised(message: str):
    fatal: list[bool] = []
    worker = service.GpuWorker(on_fatal=lambda: fatal.append(True))

    def broken() -> None:
        raise RuntimeError(message)

    with pytest.raises(RuntimeError, match="CUDA|launch"):
        worker.run(broken)

    assert fatal == [True]


def test_running_out_of_memory_and_ordinary_errors_do_not_end_the_process():
    fatal: list[bool] = []
    worker = service.GpuWorker(on_fatal=lambda: fatal.append(True))

    for message in ("CUDA out of memory. Tried to allocate 2 GiB", "bad input"):
        with pytest.raises(RuntimeError):
            worker.run(lambda message=message: (_ for _ in ()).throw(RuntimeError(message)))

    assert worker.run(lambda: "still serving") == "still serving"
    assert fatal == []


def test_audio_is_taken_from_audio_url_or_input_audio_parts_and_nothing_else():
    wav = _wav()
    url_message = [{"role": "user", "content": [{"type": "audio_url", "audio_url": {"url": _data_url(wav)}}]}]
    b64_message = [
        {"role": "user", "content": [{"type": "input_audio", "input_audio": {"data": base64.b64encode(wav).decode()}}]}
    ]

    assert service.audio_part_bytes(url_message) == wav
    assert service.audio_part_bytes(b64_message) == wav
    with pytest.raises(ValueError, match="no audio_url"):
        service.audio_part_bytes([{"role": "user", "content": "just text"}])
    with pytest.raises(ValueError, match="base64 data: URL"):
        service.audio_part_bytes(
            [{"role": "user", "content": [{"type": "audio_url", "audio_url": {"url": "http://x/a.wav"}}]}]
        )


class FakeAsr:
    def __init__(self) -> None:
        self.calls: list[tuple[str, float]] = []
        self.loaded: list[tuple[str, str]] = []

    def names(self) -> list[str]:
        return ["parakeet"]

    def transcribe(self, name: str, wav_path: str) -> str:
        with wave.open(wav_path) as clip:
            self.calls.append((name, clip.getnframes() / clip.getframerate()))
            assert (clip.getframerate(), clip.getnchannels(), clip.getsampwidth()) == (16_000, 1, 2)
        return "hello world"

    def load(self, name: str, path: str) -> None:
        if path.endswith("missing.nemo"):
            raise FileNotFoundError(f"checkpoint not found: {path}")
        self.loaded.append((name, path))


class FakeTts:
    def names(self) -> dict[str, int]:
        return {"magpie": 3}

    def synthesize(self, name: str, text: str, speaker: int, language: str) -> bytes:
        if name != "magpie":
            raise KeyError(name)
        if not 0 <= speaker < 3:
            raise ValueError("voice must be between 0 and 2")
        return _wav(1.0)


@pytest.fixture
def server():
    pytest.importorskip("soundfile")
    pytest.importorskip("soxr")
    asr = FakeAsr()
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), service.make_handler(asr, FakeTts()))
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    yield SimpleNamespaceLike(url=f"http://127.0.0.1:{httpd.server_address[1]}", asr=asr)
    httpd.shutdown()
    httpd.server_close()


class SimpleNamespaceLike:
    def __init__(self, **kwargs: Any) -> None:
        self.__dict__.update(kwargs)


def _post(url: str, body: dict[str, Any]) -> tuple[int, bytes, str]:
    request = urllib.request.Request(url, data=json.dumps(body).encode(), headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            return response.status, response.read(), response.headers.get("Content-Type", "")
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read(), exc.headers.get("Content-Type", "")


def _chat(model: str, wav: bytes) -> dict[str, Any]:
    return {
        "model": model,
        "messages": [{"role": "user", "content": [{"type": "audio_url", "audio_url": {"url": _data_url(wav)}}]}],
    }


def test_the_model_list_names_asr_and_tts_models_with_their_speakers(server: Any):
    with urllib.request.urlopen(f"{server.url}/v1/models", timeout=30) as response:
        listing = json.loads(response.read())

    assert [(m["id"], m.get("speakers")) for m in listing["data"]] == [("parakeet", None), ("magpie", 3)]


def test_a_chat_request_with_audio_is_transcribed_as_16k_mono_whatever_its_input_rate(server: Any):
    status, body, _ = _post(f"{server.url}/v1/chat/completions", _chat("parakeet", _wav(0.5, rate=22_050)))

    reply = json.loads(body)
    assert status == 200 and reply["choices"][0]["message"]["content"] == "hello world"
    assert reply["object"] == "chat.completion" and reply["model"] == "parakeet"
    assert server.asr.calls == [("parakeet", pytest.approx(0.5, abs=0.01))]


@pytest.mark.parametrize(
    ("body", "status"),
    [
        (_chat("unknown-model", _wav()), 404),
        ({"model": "parakeet", "messages": "not a list"}, 400),
        ({"model": "parakeet", "messages": [{"role": "user", "content": "no audio"}]}, 400),
    ],
)
def test_a_bad_chat_request_gets_a_clear_client_error(server: Any, body: dict[str, Any], status: int):
    code, payload, _ = _post(f"{server.url}/v1/chat/completions", body)

    assert code == status and "message" in json.loads(payload)["error"]


def test_speech_returns_a_wav_and_rejects_a_bad_voice_or_empty_text(server: Any):
    status, body, content_type = _post(f"{server.url}/v1/audio/speech", {"model": "magpie", "input": "hi", "voice": 1})
    assert (status, content_type) == (200, "audio/wav") and body[:4] == b"RIFF"

    assert _post(f"{server.url}/v1/audio/speech", {"model": "magpie", "input": "hi", "voice": 9})[0] == 400
    assert _post(f"{server.url}/v1/audio/speech", {"model": "magpie", "input": "  "})[0] == 400
    assert _post(f"{server.url}/v1/audio/speech", {"model": "magpie", "input": "hi", "voice": "x"})[0] == 400
    assert _post(f"{server.url}/v1/audio/speech", {"model": "nope", "input": "hi"})[0] == 404


def test_a_checkpoint_can_be_loaded_while_running_and_a_missing_one_is_refused(server: Any):
    status, body, _ = _post(f"{server.url}/admin/models", {"name": "cand", "path": "/models/cand.nemo"})
    assert status == 200 and server.asr.loaded == [("cand", "/models/cand.nemo")]

    status, body, _ = _post(f"{server.url}/admin/models", {"name": "cand2", "path": "/models/missing.nemo"})
    assert status == 400 and "not found" in json.loads(body)["error"]["message"]
    assert _post(f"{server.url}/admin/models", {"name": "", "path": "x"})[0] == 400


def test_models_are_given_on_the_command_line_as_name_equals_checkpoint():
    assert service.parse_asr(["a=nvidia/x", "b=/p/m.nemo"]) == [("a", "nvidia/x"), ("b", "/p/m.nemo")]
    for bad in ("noequals", "=x", "x="):
        with pytest.raises(Exception, match="NAME=CHECKPOINT"):
            service.parse_asr([bad])


def test_cuda_graph_decoding_is_turned_off_and_the_decoder_rebuilt():
    omegaconf = pytest.importorskip("omegaconf")
    rebuilt: list[Any] = []
    model = SimpleNamespaceLike(
        cfg=omegaconf.OmegaConf.create({"decoding": {"strategy": "greedy_batch", "greedy": {"max_symbols": 10}}}),
        change_decoding_strategy=lambda decoding: rebuilt.append(omegaconf.OmegaConf.to_container(decoding)),
    )

    service.disable_cuda_graph_decoding(model)

    assert rebuilt == [{"strategy": "greedy_batch", "greedy": {"max_symbols": 10, "use_cuda_graph_decoder": False}}]


def test_a_model_without_a_greedy_decoding_config_is_left_alone():
    omegaconf = pytest.importorskip("omegaconf")
    rebuilt: list[Any] = []
    for cfg in ({"decoding": {"strategy": "beam"}}, {"other": 1}):
        model = SimpleNamespaceLike(
            cfg=omegaconf.OmegaConf.create(cfg), change_decoding_strategy=lambda decoding: rebuilt.append(decoding)
        )
        service.disable_cuda_graph_decoding(model)
    service.disable_cuda_graph_decoding(
        SimpleNamespaceLike(cfg=None, change_decoding_strategy=lambda d: rebuilt.append(d))
    )

    assert rebuilt == []
