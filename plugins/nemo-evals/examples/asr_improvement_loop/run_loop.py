# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Run the ASR improvement loop around a speech model served through NeMo Helix.

One iteration:

1. Score the champion on the test set with ``ASRErrorRateMetric`` and find its weakest conditions.
2. Generate new text aimed at those conditions (Data Designer).
3. Drop every generated text that shares a run of words with a test transcript, so the loop cannot train on its
   own test set.
4. Voice the surviving texts with a TTS model (``synthesize.HelixSynthesizer``).
5. Fine-tune the model on that audio outside NeMo Helix (``asr_trainer.AsrTrainer``) and register the result as a
   new Helix model.
6. Score the challenger on the same test set and keep it only if it beats the champion
   (see ``loop_steps.decide``).

The control flow talks to a ``Platform``, so it can be tested without a deployment. ``HelixPlatform`` implements the
steps on NeMo Helix: evaluation and text generation through its APIs, synthesis through the Inference Gateway, and
training through the trainer you pass in. By default the Customizer freezes the audio tower and does not document training on audio rows, which is why
training runs outside it. ``run.py`` assembles all of this from command-line options.
"""

from __future__ import annotations

import hashlib
import json
import math
import tempfile
from collections.abc import Callable, Mapping, Sequence
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Protocol

from loop_steps import decide, overlap_gate, reference_texts, score_rows, weakest_conditions

DEFAULT_GENERATION_PROMPT = (
    "Write one natural sentence that could appear in this kind of speech: {{ condition }}. "
    "Vary the topic and the length (8 to 25 words). Return only the sentence."
)
DEFAULT_ASR_PROMPT = "Transcribe the following audio."


class LoopError(RuntimeError):
    """The loop cannot continue because a step produced nothing usable. Rerunning the iteration is safe."""


@dataclass(frozen=True)
class Candidate:
    """A generated training text. ``audio`` is a fileset path to its recording once it has one."""

    text: str
    condition: str
    audio: str | None = None


class Platform(Protocol):
    """The steps of an iteration that need a platform."""

    def evaluate(self, model: str) -> Sequence[Any]:
        """Score ``model`` on the test set and return its row scores."""

    def generate(self, conditions: Sequence[str], per_condition: int, *, champion: str) -> Sequence[Candidate]:
        """Generate about ``per_condition`` texts for each condition, for this round of improving ``champion``."""

    def synthesize(self, candidates: Sequence[Candidate]) -> Sequence[Candidate]:
        """Return the candidates with ``audio`` set where a recording could be made."""

    def train(self, base_model: str, examples: Sequence[Candidate]) -> str:
        """Fine-tune ``base_model`` on the examples and return the name of the resulting model."""


@dataclass(frozen=True)
class LoopConfig:
    weak_k: int = 3
    min_units: float = 100.0
    per_condition: int = 50
    overlap_n: int = 5
    min_improvement: float = 0.1
    max_condition_regression: float = 1.0
    confidence: float | None = None
    max_iterations: int = 3
    condition_key: str = "condition"
    text_key: str = "text"


def _finite(value: float | None) -> float | None:
    return None if value is None or math.isnan(value) else value


@dataclass
class IterationReport:
    """What one iteration did. ``status`` is ``kept``, ``rejected``, ``nothing_to_train`` or ``no_weak_conditions``."""

    iteration: int
    status: str
    champion: str
    champion_rate: float | None
    weak_conditions: list[str]
    generated: int = 0
    dropped_by_gate: int = 0
    kept_after_gate: int = 0
    with_audio: int = 0
    challenger: str | None = None
    challenger_rate: float | None = None
    keep: bool | None = None
    reason: str = ""
    change_interval: tuple[float, float] | None = None
    champion_conditions: dict[str, float | None] | None = None
    challenger_conditions: dict[str, float | None] | None = None

    def as_dict(self) -> dict[str, Any]:
        out = asdict(self)
        out["champion_rate"] = _finite(self.champion_rate)
        out["challenger_rate"] = _finite(self.challenger_rate)
        return out


def run_loop(
    platform: Platform,
    champion: str,
    config: LoopConfig = LoopConfig(),
    also_protect: Sequence[str] = (),
) -> list[IterationReport]:
    """Iterate until a challenger is rejected, nothing can be trained, or ``max_iterations`` is reached.

    The overlap gate protects the reference transcripts of the evaluation set and ``also_protect``: give it the
    transcripts of every other set you use to judge models (a dev set, a final test set), so generated text can leak
    into none of them.
    """
    rows = platform.evaluate(champion)
    scores = score_rows(rows, condition_key=config.condition_key)
    protected = [*reference_texts(rows, text_key=config.text_key), *also_protect]
    reports: list[IterationReport] = []
    for iteration in range(1, config.max_iterations + 1):
        report, champion, scores = _run_iteration(platform, iteration, champion, scores, protected, config)
        reports.append(report)
        if report.status != "kept":
            break
    return reports


def _run_iteration(
    platform: Platform, iteration: int, champion: str, scores: Any, protected: Sequence[str], config: LoopConfig
) -> tuple[IterationReport, str, Any]:
    report = IterationReport(
        iteration=iteration,
        status="no_weak_conditions",
        champion=champion,
        champion_rate=scores.total.rate,
        weak_conditions=weakest_conditions(scores, config.weak_k, min_units=config.min_units),
        champion_conditions={name: _finite(c.rate) for name, c in sorted(scores.by_condition.items())},
    )
    if not report.weak_conditions:
        report.reason = f"no condition has at least {config.min_units} reference units"
        return report, champion, scores

    candidates = list(platform.generate(report.weak_conditions, config.per_condition, champion=champion))
    gate = overlap_gate([c.text for c in candidates], protected, n=config.overlap_n)
    survivors = [candidates[i] for i in gate.kept]
    report.generated, report.dropped_by_gate, report.kept_after_gate = (
        len(candidates),
        len(gate.dropped),
        len(survivors),
    )
    if not survivors:
        report.status, report.reason = "nothing_to_train", "every generated text was dropped by the overlap gate"
        return report, champion, scores

    examples = [c for c in platform.synthesize(survivors) if c.audio]
    report.with_audio = len(examples)
    if not examples:
        raise LoopError(
            f"none of the {len(survivors)} generated texts has audio, so there is nothing to fine-tune on; "
            "check the synthesizer"
        )

    challenger = platform.train(champion, examples)
    challenger_scores = score_rows(platform.evaluate(challenger), condition_key=config.condition_key)
    decision = decide(
        scores,
        challenger_scores,
        min_improvement=config.min_improvement,
        max_condition_regression=config.max_condition_regression,
        min_units=config.min_units,
        confidence=config.confidence,
    )
    report.challenger, report.challenger_rate = challenger, challenger_scores.total.rate
    report.challenger_conditions = {name: _finite(c.rate) for name, c in sorted(challenger_scores.by_condition.items())}
    report.keep, report.reason, report.change_interval = decision.keep, decision.reason, decision.interval
    report.status = "kept" if decision.keep else "rejected"
    if decision.keep:
        return report, challenger, challenger_scores
    return report, champion, scores


Trainer = Callable[[str, Sequence[Candidate]], str]
Synthesizer = Callable[[Sequence[Candidate]], Sequence[Candidate]]


class HelixPlatform:
    """The loop's steps on NeMo Helix: evaluation and text generation through its APIs, synthesis through the gateway.

    ``test_dataset`` is a fileset JSONL with ``audio`` (a path in ``audio_fileset``), ``text`` (the reference
    transcript) and ``condition`` fields. Models are named as in ``ModelRef``, for example
    ``default/my-transcriber``, and are called through the Inference Gateway.
    """

    def __init__(
        self,
        client: Any,
        *,
        test_dataset: str,
        audio_fileset: str,
        asr_prompt: str = DEFAULT_ASR_PROMPT,
        generator_provider: str = "default/text-provider",
        generator_model: str = "text-model",
        generation_prompt: str = DEFAULT_GENERATION_PROMPT,
        trainer: Trainer,
        synthesizer: Synthesizer | None = None,
        cache_dir: Path | None = None,
        condition_descriptions: Mapping[str, str] | None = None,
        inference_params: Mapping[str, Any] | None = None,
        audio_first: bool = False,
        synthesis_provider: str = "speech",
        synthesis_model: str = "magpie",
        synthesis_fileset: str = "asr-loop-synthetic",
    ) -> None:
        self._client = client
        self._test_dataset = test_dataset
        self._audio_fileset = audio_fileset
        self._asr_prompt = asr_prompt
        self._generator_provider = generator_provider
        self._generator_model = generator_model
        self._generation_prompt = generation_prompt
        self._trainer = trainer
        self._cache_dir = cache_dir
        self._descriptions = dict(condition_descriptions or {})
        self._inference_params = {"temperature": 0, "max_tokens": 512, **(inference_params or {})}
        self._audio_first = audio_first
        if synthesizer is None:
            from synthesize import HelixSynthesizer

            synthesizer = HelixSynthesizer(
                client, provider=synthesis_provider, model=synthesis_model, fileset=synthesis_fileset
            )
        self._synthesizer = synthesizer

    def evaluate(self, model: str) -> Sequence[Any]:
        from nemo_evals.sdk import Evaluator, FilesetRef
        from nhx_evals_sdk import ASRErrorRateMetric, InferenceParams, ModelRef, RunConfigOnlineModel

        job = Evaluator.from_client(self._client).submit(
            metric=ASRErrorRateMetric(
                reference="{{ item.text }}",
                candidate="{{ sample.output_text | default('', true) | trim }}",
                unit="word",
            ),
            dataset=FilesetRef(root=self._test_dataset),
            config=RunConfigOnlineModel(inference=InferenceParams(**self._inference_params)),
            target=ModelRef(root=model),
            prompt_template={
                "messages": [
                    {
                        "role": "user",
                        "content": self._content(),
                    },
                ],
            },
        )
        job.wait_until_done()
        return job.get_result().row_scores

    def generate(self, conditions: Sequence[str], per_condition: int, *, champion: str) -> Sequence[Candidate]:
        """Generate text with Data Designer. With a ``cache_dir`` the result is kept per champion and request, so
        running the same iteration again trains on the same text instead of a fresh, different sample."""
        cache = self._cache_path(conditions, per_condition, champion)
        if cache is not None and cache.exists():
            return [Candidate(**row) for row in json.loads(cache.read_text(encoding="utf-8"))]
        candidates = self._generate(conditions, per_condition)
        if cache is not None:
            cache.parent.mkdir(parents=True, exist_ok=True)
            cache.write_text(json.dumps([asdict(c) for c in candidates]), encoding="utf-8")
        return candidates

    def _cache_path(self, conditions: Sequence[str], per_condition: int, champion: str) -> Path | None:
        if self._cache_dir is None:
            return None
        key = json.dumps(
            [
                champion,
                sorted(conditions),
                per_condition,
                self._generator_provider,
                self._generator_model,
                self._generation_prompt,
                self._descriptions,
            ]
        )
        return self._cache_dir / f"generated-{hashlib.sha1(key.encode()).hexdigest()[:16]}.json"

    def _generate(self, conditions: Sequence[str], per_condition: int) -> list[Candidate]:
        import data_designer.config as dd
        from nemo_data_designer_plugin.sdk.resources import DataDesignerResource

        builder = dd.DataDesignerConfigBuilder(
            [dd.ModelConfig(provider=self._generator_provider, model=self._generator_model, alias="text")]
        )
        builder.add_column(
            dd.SamplerColumnConfig(
                name="condition",
                sampler_type=dd.SamplerType.CATEGORY,
                params=dd.CategorySamplerParams(values=[self._describe(c) for c in conditions]),
            )
        )
        builder.add_column(dd.LLMTextColumnConfig(name="text", prompt=self._generation_prompt, model_alias="text"))
        job = DataDesignerResource(self._client).create(
            builder, num_records=per_condition * len(conditions), wait_until_done=True
        )
        with tempfile.TemporaryDirectory() as artifacts:  # without a path it would write a folder into the cwd
            frame = job.download_artifacts(path=artifacts).load_dataset()
        by_description = {self._describe(c): c for c in conditions}
        return [
            Candidate(text=str(row.text), condition=by_description.get(str(row.condition), str(row.condition)))
            for row in frame.itertuples()
        ]

    def _describe(self, condition: str) -> str:
        """What the text model is told about a condition: its description, or its name if it has none."""
        return self._descriptions.get(condition, condition)

    def _content(self) -> list[dict[str, Any]]:
        """The user turn: the instruction and the clip, in the order the model expects."""
        parts: list[dict[str, Any]] = [
            {"type": "text", "text": self._asr_prompt},
            {"type": "audio_url", "audio_url": {"url": f"fileset://{self._audio_fileset}#{{{{ item.audio }}}}"}},
        ]
        return parts[::-1] if self._audio_first else parts

    def synthesize(self, candidates: Sequence[Candidate]) -> Sequence[Candidate]:
        return self._synthesizer(candidates)

    def train(self, base_model: str, examples: Sequence[Candidate]) -> str:
        return self._trainer(base_model, examples)
