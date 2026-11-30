# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Turn generated text into audio with a TTS model behind NeMo Helix, and store the clips in a fileset.

The TTS model is called through the Inference Gateway's provider route, which streams binary responses. The model
routes parse every response as JSON and answer 502 for audio, so they cannot be used here. Each text is voiced by one
of several speakers in turn, so the training data is not one voice. Clips are validated (16 kHz mono PCM, a sane
length) before they are stored.

File names come from a hash of the voice and text, so running the same iteration again finds its clips already in
the fileset and does not voice them twice. A text that fails to synthesize is returned without audio and logged; the
loop trains on the rest.
"""

from __future__ import annotations

import hashlib
import io
import json
import logging
import wave
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

from run_loop import Candidate

logger = logging.getLogger(__name__)

SAMPLE_RATE = 16_000


class SynthesisError(RuntimeError):
    """A clip could not be made, or the synthesizer produced nothing usable."""


def clip_path(model: str, speaker: int, language: str, text: str) -> str:
    """Where a clip lives in the fileset. The same voice, language and text always give the same path."""
    digest = hashlib.sha1(f"{model}\x1f{speaker}\x1f{language}\x1f{text}".encode()).hexdigest()[:20]
    return f"audio/{digest}.wav"


def validate_wav(data: bytes, *, sample_rate: int, min_seconds: float, max_seconds: float) -> float:
    """The clip's length in seconds, or ``SynthesisError`` if it is not a usable 16-bit mono clip at ``sample_rate``."""
    try:
        with wave.open(io.BytesIO(data)) as clip:
            channels, width, rate, frames = (
                clip.getnchannels(),
                clip.getsampwidth(),
                clip.getframerate(),
                clip.getnframes(),
            )
    except (wave.Error, EOFError) as exc:
        raise SynthesisError(f"the TTS response is not a WAV file: {exc}") from exc
    if (channels, width, rate) != (1, 2, sample_rate):
        raise SynthesisError(f"expected 16-bit mono {sample_rate} Hz, got {width * 8}-bit, {channels} ch, {rate} Hz")
    seconds = frames / rate
    if not min_seconds <= seconds <= max_seconds:
        raise SynthesisError(f"clip is {seconds:.2f} s, outside {min_seconds}-{max_seconds} s")
    return seconds


@dataclass(frozen=True)
class SynthesisReport:
    requested: int
    reused: int
    synthesized: int
    failed: int
    manifest: str | None


class HelixSynthesizer:
    """Voice candidates with a TTS provider and write the clips and a manifest to a fileset.

    Call it with candidates; it returns them in order, with ``audio`` set to the clip's path in ``fileset`` where a
    clip exists. ``last_report`` describes the latest call.
    """

    def __init__(
        self,
        client: Any,
        *,
        provider: str = "speech",
        model: str = "magpie",
        fileset: str = "asr-loop-synthetic",
        workspace: str = "default",
        speakers: Sequence[int] = (0, 1, 2, 3),
        language: str = "en",
        sample_rate: int = SAMPLE_RATE,
        min_seconds: float = 0.5,
        max_seconds: float = 30.0,
    ) -> None:
        if not speakers:
            raise ValueError("speakers must not be empty")
        self._client = client
        self._provider, self._model = provider, model
        self._fileset, self._workspace = fileset, workspace
        self._speakers = list(speakers)
        self._language, self._sample_rate = language, sample_rate
        self._min_seconds, self._max_seconds = min_seconds, max_seconds
        self.last_report: SynthesisReport | None = None

    def __call__(self, candidates: Sequence[Candidate]) -> list[Candidate]:
        from nemo_helix_plugin.files.types import CreateFilesetRequest, FilesetPurpose

        self._client.files.create_fileset(
            workspace=self._workspace,
            exist_ok=True,
            body=CreateFilesetRequest(
                name=self._fileset,
                description="Synthetic speech for the ASR improvement loop",
                purpose=FilesetPurpose.DATASET,
            ),
        )
        existing = self._stored("audio/")
        out: list[Candidate] = []
        rows: list[dict[str, Any]] = []
        reused = synthesized = failed = 0
        for index, candidate in enumerate(candidates):
            speaker = self._speakers[index % len(self._speakers)]
            path = clip_path(self._model, speaker, self._language, candidate.text)
            try:
                if path in existing:
                    reused += 1
                    seconds = None
                else:
                    wav = self._speak(candidate.text, speaker)
                    seconds = validate_wav(
                        wav, sample_rate=self._sample_rate, min_seconds=self._min_seconds, max_seconds=self._max_seconds
                    )
                    self._client.files.upload_file(
                        workspace=self._workspace, name=self._fileset, path=path, content=wav
                    )
                    synthesized += 1
            except Exception as exc:  # one bad row must not stop the others
                failed += 1
                logger.warning("no audio for %r (speaker %d): %s", candidate.text[:60], speaker, exc)
                out.append(Candidate(candidate.text, candidate.condition, None))
                continue
            rows.append(
                {
                    "audio": path,
                    "text": candidate.text,
                    "condition": candidate.condition,
                    "speaker": speaker,
                    "duration": seconds,
                }
            )
            out.append(Candidate(candidate.text, candidate.condition, path))
        manifest = self._write_manifest(rows) if rows else None
        self.last_report = SynthesisReport(len(candidates), reused, synthesized, failed, manifest)
        logger.info("synthesis: %s", self.last_report)
        if candidates and not rows:
            raise SynthesisError(
                f"no clip could be made for any of {len(candidates)} texts; check the TTS provider {self._provider!r}"
            )
        return out

    def _stored(self, prefix: str) -> set[str]:
        listing = self._client.files.list_files(
            workspace=self._workspace, name=self._fileset, query_params={"path": prefix}
        ).model_dump()
        return {entry["path"] for entry in listing.get("data", [])}

    def _speak(self, text: str, speaker: int) -> bytes:
        from nemo_helix_plugin.inference_gateway.client import InferenceGatewayClient
        from nemo_helix_plugin.inference_gateway.types import JsonBody

        response = InferenceGatewayClient.from_client(self._client).stream_provider(
            workspace=self._workspace,
            name=self._provider,
            trailing_uri="v1/audio/speech",
            body=JsonBody({"model": self._model, "input": text, "voice": speaker, "language": self._language}),
        )
        return response.read()

    def _write_manifest(self, rows: list[dict[str, Any]]) -> str:
        digest = hashlib.sha1("\n".join(sorted(row["audio"] for row in rows)).encode()).hexdigest()[:12]
        path = f"manifests/{digest}.jsonl"
        if path in self._stored("manifests/"):
            return path  # same clips, same manifest: a rerun leaves it as it was (reused clips have no duration here)
        body = "".join(json.dumps(row) + "\n" for row in rows).encode()
        self._client.files.upload_file(workspace=self._workspace, name=self._fileset, path=path, content=body)
        return path
