# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""The TTS step: clip paths, clip validation, and the synthesizer's handling of failures and reruns."""

from __future__ import annotations

import importlib.util
import io
import json
import sys
import wave
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import Any

import pytest

EXAMPLE = Path(__file__).resolve().parents[1] / "examples/asr_improvement_loop"


def _load(name: str, path: Path) -> ModuleType:
    # No bytecode: a `__pycache__` beside the example would be uploaded with it.
    sys.path.insert(0, str(path.parent))
    writes_bytecode, sys.dont_write_bytecode = sys.dont_write_bytecode, True
    try:
        spec = importlib.util.spec_from_file_location(name, path)
        assert spec is not None and spec.loader is not None
        module = importlib.util.module_from_spec(spec)
        sys.modules[name] = module
        spec.loader.exec_module(module)
    finally:
        sys.dont_write_bytecode = writes_bytecode
        sys.path.remove(str(path.parent))
    return module


run_loop = _load("run_loop", EXAMPLE / "run_loop.py")
synth = _load("synthesize", EXAMPLE / "synthesize.py")
Candidate = run_loop.Candidate


def _wav(seconds: float = 1.0, *, rate: int = 16_000, channels: int = 1, width: int = 2) -> bytes:
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as clip:
        clip.setnchannels(channels)
        clip.setsampwidth(width)
        clip.setframerate(rate)
        clip.writeframes(b"\x00" * (int(seconds * rate) * channels * width))
    return buffer.getvalue()


def test_clip_path_is_stable_and_depends_on_voice_language_and_text():
    base = synth.clip_path("magpie", 0, "en", "hello there")

    assert base == synth.clip_path("magpie", 0, "en", "hello there")
    assert base.startswith("audio/") and base.endswith(".wav")
    assert (
        len(
            {
                base,
                synth.clip_path("magpie", 1, "en", "hello there"),
                synth.clip_path("magpie", 0, "es", "hello there"),
                synth.clip_path("magpie", 0, "en", "hello there!"),
                synth.clip_path("other", 0, "en", "hello there"),
            }
        )
        == 5
    )


def test_validate_wav_returns_the_length_of_a_good_clip():
    assert synth.validate_wav(_wav(1.5), sample_rate=16_000, min_seconds=0.5, max_seconds=30) == pytest.approx(1.5)


@pytest.mark.parametrize(
    ("data", "message"),
    [
        (_wav(rate=22_050), "22050 Hz"),
        (_wav(channels=2), "2 ch"),
        (_wav(width=1), "8-bit"),
        (_wav(0.1), "outside"),
        (_wav(40), "outside"),
        (b"not a wav file at all", "not a WAV"),
        (b"", "not a WAV"),
    ],
)
def test_validate_wav_rejects_unusable_clips(data: bytes, message: str):
    with pytest.raises(synth.SynthesisError, match=message):
        synth.validate_wav(data, sample_rate=16_000, min_seconds=0.5, max_seconds=30)


class FakeFiles:
    def __init__(self) -> None:
        self.stored: dict[str, bytes] = {}
        self.filesets: list[dict[str, Any]] = []
        self.listing_params: list[Any] = []

    def create_fileset(self, **kwargs: Any) -> None:
        self.filesets.append(kwargs)

    def list_files(self, *, workspace: str, name: str, query_params: Any = None) -> Any:
        self.listing_params.append(query_params)
        prefix = (query_params or {}).get("path", "")
        data = [{"path": path} for path in self.stored if path.startswith(prefix)]
        return SimpleNamespace(model_dump=lambda: {"data": data})

    def upload_file(self, *, workspace: str, name: str, path: str, content: bytes) -> None:
        self.stored[path] = content


def _synthesizer(monkeypatch: pytest.MonkeyPatch, *, fail_on: tuple[str, ...] = (), wav: bytes | None = None):
    files = FakeFiles()
    spoken: list[tuple[str, int]] = []

    def fake_speak(self: Any, text: str, speaker: int) -> bytes:
        spoken.append((text, speaker))
        if any(marker in text for marker in fail_on):
            raise RuntimeError("tts is down for this row")
        return _wav() if wav is None else wav

    monkeypatch.setattr(synth.HelixSynthesizer, "_speak", fake_speak)
    instance = synth.HelixSynthesizer(SimpleNamespace(files=files), speakers=(0, 1, 2))
    return instance, files, spoken


TEXTS = [Candidate(f"sentence number {i}", "noisy" if i % 2 else "clean") for i in range(5)]


def test_candidates_are_voiced_by_speakers_in_turn_and_stored_with_a_manifest(monkeypatch: pytest.MonkeyPatch):
    synthesizer, files, spoken = _synthesizer(monkeypatch)

    out = synthesizer(TEXTS)

    assert [speaker for _, speaker in spoken] == [0, 1, 2, 0, 1]
    assert [c.text for c in out] == [c.text for c in TEXTS]
    assert all(c.audio in files.stored for c in out)
    manifest = next(path for path in files.stored if path.startswith("manifests/"))
    rows = [json.loads(line) for line in files.stored[manifest].decode().splitlines()]
    assert [(r["text"], r["condition"], r["speaker"]) for r in rows] == [
        (c.text, c.condition, i % 3) for i, c in enumerate(TEXTS)
    ]
    assert all(r["duration"] == pytest.approx(1.0) for r in rows)
    assert synthesizer.last_report == synth.SynthesisReport(5, 0, 5, 0, manifest)


def test_a_failed_row_is_returned_without_audio_and_the_rest_are_kept(monkeypatch: pytest.MonkeyPatch):
    synthesizer, files, _ = _synthesizer(monkeypatch, fail_on=("number 1", "number 3"))

    out = synthesizer(TEXTS)

    assert [c.audio is not None for c in out] == [True, False, True, False, True]
    assert synthesizer.last_report.failed == 2
    assert synthesizer.last_report.synthesized == 3
    manifest_rows = files.stored[synthesizer.last_report.manifest].decode().splitlines()
    assert len(manifest_rows) == 3


def test_a_clip_that_fails_validation_counts_as_a_failed_row(monkeypatch: pytest.MonkeyPatch):
    synthesizer, files, _ = _synthesizer(monkeypatch, wav=_wav(0.05))

    with pytest.raises(synth.SynthesisError, match="no clip could be made for any of 5 texts"):
        synthesizer(TEXTS)

    assert files.stored == {}


def test_when_every_row_fails_the_error_names_the_provider(monkeypatch: pytest.MonkeyPatch):
    synthesizer, _, _ = _synthesizer(monkeypatch, fail_on=("sentence",))

    with pytest.raises(synth.SynthesisError, match="speech"):
        synthesizer(TEXTS)


def test_running_the_same_candidates_again_reuses_the_stored_clips(monkeypatch: pytest.MonkeyPatch):
    synthesizer, files, spoken = _synthesizer(monkeypatch)
    first = synthesizer(TEXTS)
    calls_after_first = len(spoken)
    stored_after_first = dict(files.stored)

    second = synthesizer(TEXTS)

    assert len(spoken) == calls_after_first  # nothing was voiced again
    assert [c.audio for c in second] == [c.audio for c in first]
    assert files.stored == stored_after_first
    assert synthesizer.last_report.reused == 5 and synthesizer.last_report.synthesized == 0
    assert {"path": "audio/"} in files.listing_params


def test_a_rerun_after_a_partial_failure_only_voices_the_missing_rows(monkeypatch: pytest.MonkeyPatch):
    broken, files, _ = _synthesizer(monkeypatch, fail_on=("number 2",))
    broken(TEXTS)
    monkeypatch.undo()
    repaired = synth.HelixSynthesizer(SimpleNamespace(files=files), speakers=(0, 1, 2))
    spoken: list[str] = []
    monkeypatch.setattr(synth.HelixSynthesizer, "_speak", lambda self, text, speaker: spoken.append(text) or _wav())

    out = repaired(TEXTS)

    assert spoken == ["sentence number 2"]
    assert all(c.audio for c in out)


def test_the_synthesizer_needs_at_least_one_speaker():
    with pytest.raises(ValueError, match="speakers"):
        synth.HelixSynthesizer(SimpleNamespace(files=FakeFiles()), speakers=())
