# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""The ASR improvement loop's control flow, with a fake platform, and its Helix adapter with the SDK calls mocked."""

from __future__ import annotations

import dataclasses
import importlib.util
import json
import sys
from collections.abc import Sequence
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


loop = _load("run_loop", EXAMPLE / "run_loop.py")
_load("synthesize", EXAMPLE / "synthesize.py")  # HelixPlatform imports it when it builds its default synthesizer
Candidate = loop.Candidate


def _rows(**conditions: tuple[float, float]) -> list[dict[str, Any]]:
    return [
        {
            "item": {"condition": name, "text": f"test sentence for {name} speech with more words"},
            "metrics": {"asr": [{"name": "errors", "value": e}, {"name": "units", "value": u}]},
        }
        for name, (e, u) in conditions.items()
    ]


class FakePlatform:
    """Scores come from a table keyed by model name; the other steps record what they were given."""

    def __init__(
        self,
        scores: dict[str, list[dict[str, Any]]],
        candidates: list[Any] | None = None,
        add_audio: bool = True,
    ) -> None:
        self.scores = scores
        self.candidates = candidates if candidates is not None else []
        self.add_audio = add_audio
        self.evaluated: list[str] = []
        self.generated_for: list[tuple[list[str], int]] = []
        self.synthesized: list[list[Any]] = []
        self.trained: list[tuple[str, list[Any]]] = []

    def evaluate(self, model: str) -> list[dict[str, Any]]:
        self.evaluated.append(model)
        return self.scores[model]

    def generate(self, conditions: Sequence[str], per_condition: int, *, champion: str) -> list[Any]:
        self.generated_for.append((list(conditions), per_condition))
        return list(self.candidates)

    def synthesize(self, candidates: Sequence[Any]) -> list[Any]:
        self.synthesized.append(list(candidates))
        if not self.add_audio:
            return list(candidates)
        return [Candidate(c.text, c.condition, f"clips/{index}.wav") for index, c in enumerate(candidates)]

    def train(self, base_model: str, examples: Sequence[Any]) -> str:
        self.trained.append((base_model, list(examples)))
        return f"model-v{len(self.trained) + 1}"


CONFIG = loop.LoopConfig(weak_k=1, min_units=50, per_condition=3, overlap_n=5, max_iterations=3)
CANDIDATES = [
    Candidate("a fresh sentence about noisy kitchens", "noisy"),
    Candidate("test sentence for noisy speech with more words", "noisy"),  # copies a test sentence: dropped
    Candidate("another unrelated line of text here", "noisy"),
]


def test_a_better_challenger_becomes_the_champion_and_the_loop_runs_again():
    platform = FakePlatform(
        {
            "v1": _rows(clean=(5, 100), noisy=(40, 100)),
            "model-v2": _rows(clean=(5, 100), noisy=(30, 100)),
            "model-v3": _rows(clean=(5, 100), noisy=(30, 100)),  # no further gain: rejected
        },
        CANDIDATES,
    )

    reports = loop.run_loop(platform, "v1", CONFIG)

    assert [r.status for r in reports] == ["kept", "rejected"]
    assert [r.champion for r in reports] == ["v1", "model-v2"]
    assert reports[0].weak_conditions == ["noisy"]
    assert reports[0].challenger == "model-v2"
    assert reports[0].challenger_rate == pytest.approx(17.5)
    assert platform.generated_for[0] == (["noisy"], 3)


def test_the_gate_runs_before_synthesis_and_training_gets_only_audio_examples():
    platform = FakePlatform({"v1": _rows(noisy=(40, 100)), "model-v2": _rows(noisy=(10, 100))}, CANDIDATES)

    report = loop.run_loop(platform, "v1", dataclasses.replace(CONFIG, max_iterations=1))[0]

    assert [c.text for c in platform.synthesized[0]] == [CANDIDATES[0].text, CANDIDATES[2].text]
    assert report.generated == 3
    assert report.dropped_by_gate == 1
    assert report.kept_after_gate == 2
    assert report.with_audio == 2
    assert all(example.audio for _, examples in platform.trained for example in examples)


def test_a_rejected_challenger_leaves_the_champion_and_stops():
    platform = FakePlatform({"v1": _rows(noisy=(40, 100)), "model-v2": _rows(noisy=(60, 100))}, CANDIDATES)

    reports = loop.run_loop(platform, "v1", CONFIG)

    assert [r.status for r in reports] == ["rejected"]
    assert reports[0].keep is False
    assert platform.evaluated == ["v1", "model-v2"]


def test_without_any_audio_the_loop_fails_loudly_and_trains_nothing():
    platform = FakePlatform({"v1": _rows(noisy=(40, 100))}, CANDIDATES, add_audio=False)

    with pytest.raises(loop.LoopError, match="none of the 2 generated texts has audio"):
        loop.run_loop(platform, "v1", CONFIG)

    assert platform.trained == []
    assert platform.evaluated == ["v1"]


def test_when_the_gate_drops_everything_nothing_is_trained():
    leaking = [Candidate("test sentence for noisy speech with more words", "noisy")]
    platform = FakePlatform({"v1": _rows(noisy=(40, 100))}, leaking)

    reports = loop.run_loop(platform, "v1", CONFIG)

    assert [r.status for r in reports] == ["nothing_to_train"]
    assert platform.synthesized == []


def test_no_weak_condition_with_enough_support_ends_the_loop():
    platform = FakePlatform({"v1": _rows(noisy=(40, 10))}, CANDIDATES)

    reports = loop.run_loop(platform, "v1", CONFIG)

    assert [r.status for r in reports] == ["no_weak_conditions"]
    assert platform.generated_for == []


def test_reports_are_json_serializable_even_when_a_rate_is_undefined():
    platform = FakePlatform({"v1": _rows(noisy=(0, 0))}, CANDIDATES)

    reports = loop.run_loop(platform, "v1", CONFIG)

    text = json.dumps([r.as_dict() for r in reports], allow_nan=False)
    assert '"champion_rate": null' in text


# --- The Helix adapter, with the SDK calls mocked ---


class _Job:
    def __init__(self, rows: list[Any] | None = None) -> None:
        self.rows = rows or []
        self.waited = False

    def wait_until_done(self, *args: Any, **kwargs: Any) -> None:
        self.waited = True

    def get_result(self) -> Any:
        return SimpleNamespace(row_scores=self.rows)


def test_helix_platform_evaluates_with_the_asr_metric_and_a_fileset_audio_prompt(monkeypatch: pytest.MonkeyPatch):
    pytest.importorskip("nemo_evals.sdk")
    from nemo_evals import sdk
    from nhx_evals_sdk import ASRErrorRateMetric

    seen: dict[str, Any] = {}
    job = _Job(rows=["row-1"])

    class FakeEvaluator:
        @classmethod
        def from_client(cls, client: Any) -> FakeEvaluator:
            seen["client"] = client
            return cls()

        def submit(self, **kwargs: Any) -> _Job:
            seen.update(kwargs)
            return job

    monkeypatch.setattr(sdk, "Evaluator", FakeEvaluator)
    platform = loop.HelixPlatform(
        "client",
        trainer=lambda base, examples: "default/new",
        test_dataset="default/speech-clips#manifest.jsonl",
        audio_fileset="default/speech-clips",
    )

    assert platform.evaluate("default/transcriber") == ["row-1"]

    assert job.waited
    assert isinstance(seen["metric"], ASRErrorRateMetric)
    assert seen["metric"].unit == "word"
    assert seen["target"].root == "default/transcriber"
    assert seen["dataset"].root == "default/speech-clips#manifest.jsonl"
    content = seen["prompt_template"]["messages"][0]["content"]
    assert content[0] == {"type": "text", "text": "Transcribe the following audio."}
    assert content[1]["audio_url"]["url"] == "fileset://default/speech-clips#{{ item.audio }}"


def test_helix_platform_generates_text_with_data_designer(monkeypatch: pytest.MonkeyPatch):
    pytest.importorskip("nemo_data_designer_plugin.sdk.resources")
    import pandas as pd
    from nemo_data_designer_plugin.sdk import resources

    seen: dict[str, Any] = {}

    class FakeResults:
        def load_dataset(self) -> Any:
            return pd.DataFrame({"condition": ["noisy", "noisy"], "text": ["one line", "two lines"]})

    class FakeJob:
        def download_artifacts(self, path: Any = None) -> FakeResults:
            seen["artifacts_path"] = path
            return FakeResults()

    class FakeDataDesigner:
        def __init__(self, client: Any) -> None:
            seen["client"] = client

        def create(self, config_builder: Any, **kwargs: Any) -> FakeJob:
            seen["builder"] = config_builder
            seen.update(kwargs)
            return FakeJob()

    monkeypatch.setattr(resources, "DataDesignerResource", FakeDataDesigner)
    platform = loop.HelixPlatform(
        "client",
        trainer=lambda base, examples: "default/new",
        test_dataset="default/speech-clips#manifest.jsonl",
        audio_fileset="default/speech-clips",
        generator_provider="default/text-provider",
        generator_model="some/text-model",
    )

    candidates = platform.generate(["noisy", "accented"], per_condition=5, champion="default/champ")

    assert candidates == [Candidate("one line", "noisy"), Candidate("two lines", "noisy")]
    # The artifacts go to a temporary directory that is gone afterwards, not into the working directory.
    assert seen["artifacts_path"] is not None and not Path(seen["artifacts_path"]).exists()
    assert seen["num_records"] == 10
    assert seen["wait_until_done"] is True
    columns = {column.name: column for column in seen["builder"].get_column_configs()}
    assert list(columns["condition"].params.values) == ["noisy", "accented"]
    assert "{{ condition }}" in columns["text"].prompt


def test_helix_platform_uses_the_given_trainer_and_synthesizer():
    calls: list[Any] = []
    platform = loop.HelixPlatform(
        "client",
        test_dataset="default/speech-clips#manifest.jsonl",
        audio_fileset="default/speech-clips",
        trainer=lambda base, examples: calls.append(("train", base, len(examples))) or "default/new",
        synthesizer=lambda candidates: [Candidate(c.text, c.condition, "clips/x.wav") for c in candidates],
    )

    assert platform.synthesize([Candidate("t", "noisy")])[0].audio == "clips/x.wav"
    assert platform.train("default/base", [Candidate("t", "noisy", "clips/x.wav")]) == "default/new"
    assert calls == [("train", "default/base", 1)]


def test_helix_platform_voices_text_with_the_tts_synthesizer_by_default():
    platform = loop.HelixPlatform(
        "client",
        trainer=lambda base, examples: "default/new",
        test_dataset="default/speech-clips#manifest.jsonl",
        audio_fileset="default/speech-clips",
        synthesis_provider="my-tts",
        synthesis_model="voice-model",
        synthesis_fileset="my-synth",
    )

    synthesizer = platform._synthesizer
    assert type(synthesizer).__name__ == "HelixSynthesizer"
    assert (synthesizer._provider, synthesizer._model, synthesizer._fileset) == ("my-tts", "voice-model", "my-synth")


def test_generated_text_is_cached_per_champion_so_a_rerun_trains_on_the_same_text(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    platform = loop.HelixPlatform(
        "client",
        trainer=lambda base, examples: "default/new",
        test_dataset="default/speech-clips#manifest.jsonl",
        audio_fileset="default/speech-clips",
        cache_dir=tmp_path / "cache",
    )
    samples = iter(range(100))
    monkeypatch.setattr(
        platform,
        "_generate",
        lambda conditions, per_condition: [Candidate(f"sample {next(samples)}", conditions[0])],
    )

    first = platform.generate(["noisy"], 3, champion="default/a")

    assert platform.generate(["noisy"], 3, champion="default/a") == first  # same iteration: same text
    assert platform.generate(["noisy"], 3, champion="default/b") != first  # a new champion: new text
    assert platform.generate(["noisy"], 4, champion="default/a") != first  # a different request: new text


def test_conditions_are_described_to_the_text_model_and_mapped_back(monkeypatch: pytest.MonkeyPatch):
    pytest.importorskip("nemo_data_designer_plugin.sdk.resources")
    import pandas as pd
    from nemo_data_designer_plugin.sdk import resources

    seen: dict[str, Any] = {}
    meeting = "a noisy business meeting with interruptions"

    class FakeJob:
        def download_artifacts(self, path: Any = None) -> Any:
            frame = pd.DataFrame({"condition": [meeting, "accented"], "text": ["let us move on", "good day"]})
            return SimpleNamespace(load_dataset=lambda: frame)

    class FakeDataDesigner:
        def __init__(self, client: Any) -> None:
            pass

        def create(self, config_builder: Any, **kwargs: Any) -> FakeJob:
            seen["builder"] = config_builder
            return FakeJob()

    monkeypatch.setattr(resources, "DataDesignerResource", FakeDataDesigner)
    platform = loop.HelixPlatform(
        "client",
        trainer=lambda base, examples: "default/new",
        test_dataset="default/speech-clips#manifest.jsonl",
        audio_fileset="default/speech-clips",
        condition_descriptions={"meeting": meeting},
    )

    candidates = platform.generate(["meeting", "accented"], per_condition=1, champion="default/champ")

    columns = {column.name: column for column in seen["builder"].get_column_configs()}
    assert list(columns["condition"].params.values) == [meeting, "accented"]  # undescribed conditions keep their name
    assert candidates == [Candidate("let us move on", "meeting"), Candidate("good day", "accented")]


def test_reports_carry_the_rates_by_condition_before_and_after():
    platform = FakePlatform(
        {"v1": _rows(clean=(5, 100), noisy=(40, 100)), "model-v2": _rows(clean=(6, 100), noisy=(30, 100))}, CANDIDATES
    )

    report = loop.run_loop(platform, "v1", dataclasses.replace(CONFIG, max_iterations=1))[0]

    assert report.champion_conditions == {"clean": 5.0, "noisy": 40.0}
    assert report.challenger_conditions == {"clean": 6.0, "noisy": 30.0}
    assert json.loads(json.dumps(report.as_dict(), allow_nan=False))["challenger_conditions"]["noisy"] == 30.0


def _platform(**kwargs: Any):
    return loop.HelixPlatform(
        "client",
        trainer=lambda base, examples: "default/new",
        test_dataset="default/clips#manifest.jsonl",
        audio_fileset="default/clips",
        **kwargs,
    )


def test_the_instruction_comes_before_the_clip_unless_the_model_wants_the_clip_first():
    default = _platform()._content()
    audio_first = _platform(audio_first=True)._content()

    assert [part["type"] for part in default] == ["text", "audio_url"]
    assert [part["type"] for part in audio_first] == ["audio_url", "text"]
    assert audio_first[1]["text"] == default[0]["text"] == "Transcribe the following audio."


def test_extra_inference_parameters_reach_the_evaluation_and_override_the_defaults(monkeypatch: pytest.MonkeyPatch):
    pytest.importorskip("nemo_evals.sdk")
    from nemo_evals import sdk

    seen: dict[str, Any] = {}

    class FakeEvaluator:
        @classmethod
        def from_client(cls, client: Any) -> FakeEvaluator:
            return cls()

        def submit(self, **kwargs: Any) -> _Job:
            seen.update(kwargs)
            return _Job()

    monkeypatch.setattr(sdk, "Evaluator", FakeEvaluator)
    _platform(
        inference_params={"max_tokens": 256, "extra_body": {"chat_template_kwargs": {"enable_thinking": False}}}
    ).evaluate("default/model")

    inference = seen["config"].inference
    assert (inference.temperature, inference.max_tokens) == (0, 256)
    assert inference.extra_body == {"chat_template_kwargs": {"enable_thinking": False}}  # vLLM fields go in extra_body
