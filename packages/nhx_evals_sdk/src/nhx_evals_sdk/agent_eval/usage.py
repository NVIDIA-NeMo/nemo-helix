# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Token usage of a finished run, saved as ``usage.json`` beside its results.

The counts come from what the run already kept: the model calls its runner recorded, or the total its agent
reported. The file holds counts, times, model names and IDs, never a prompt, an answer or tool output.
"""

from __future__ import annotations

from collections import Counter, defaultdict
from collections.abc import Mapping, Sequence
from typing import Literal, Self

from nhx_evals_sdk.agent_eval.results import AgentEvalResult
from nhx_evals_sdk.agent_eval.trials import (
    RESPONSE_MODEL_KEY,
    AgentEvalTrial,
    AgentEvalTrialStatus,
    FiniteNonNegativeFloat,
    NonNegativeTokenCount,
    RunnerInfo,
    TrialMeasurements,
)
from nhx_evals_sdk.agent_inference import STREAM_ERROR_KEY
from nhx_evals_sdk.values.evidence import EVIDENCE_FORMAT_JSON, EVIDENCE_TRACE, EvidenceDescriptor
from pydantic import BaseModel, Field, computed_field

#: Evidence key under which a runner keeps the tokens of one trial by model, as :class:`UsageByModel`.
EVIDENCE_USAGE_BY_MODEL = "usage_by_model"
#: :attr:`TraceLink.path` of a trace that is stored in the trial's own row instead of a file.
INLINE_TRACE_PATH = "trials.jsonl"
#: Where each runner that can repeat a task keeps the number of repeats in its ``RunnerInfo.config``.
_REPEATS_KEYS = {"gym": "num_repeats", "harbor": "n_attempts"}

#: Whether counts were added up from recorded model calls or come from the agent's own report.
UsageSource = Literal["model_calls", "agent"]


class TokenUsage(BaseModel):
    """Token counts. One that nobody reported stays null, so it can't be read as zero."""

    input_tokens: NonNegativeTokenCount | None = Field(
        default=None, description="All input tokens, including the cached ones."
    )
    cached_input_tokens: NonNegativeTokenCount | None = Field(
        default=None, description="Input tokens read from a prompt cache."
    )
    cache_write_input_tokens: NonNegativeTokenCount | None = Field(
        default=None, description="Input tokens written to a prompt cache."
    )
    output_tokens: NonNegativeTokenCount | None = Field(
        default=None, description="All output tokens, including reasoning."
    )

    @computed_field(description="Input plus output. Cached tokens are already in the input, so they add nothing.")
    @property
    def total_tokens(self) -> int | None:
        if self.input_tokens is None and self.output_tokens is None:
            return None
        return (self.input_tokens or 0) + (self.output_tokens or 0)

    @classmethod
    def from_measurements(cls, measured: TrialMeasurements) -> Self:
        return cls(
            input_tokens=measured.prompt_tokens,
            cached_input_tokens=measured.cache_read_tokens,
            cache_write_input_tokens=measured.cache_creation_tokens,
            output_tokens=measured.completion_tokens,
        )

    def add(self, other: TokenUsage) -> None:
        """Add ``other`` to this in place, leaving null what neither of them reports."""
        for name in type(self).model_fields.keys() & type(other).model_fields.keys():
            count = getattr(other, name)
            if count is not None:
                setattr(self, name, (getattr(self, name) or 0) + count)

    def beyond(self, known: TokenUsage) -> TokenUsage:
        """How much more this has of each count than ``known``. A count this doesn't have stays null."""
        more = TokenUsage()
        for name in TokenUsage.model_fields:
            count = getattr(self, name)
            if count is not None:
                setattr(more, name, max(0, count - (getattr(known, name) or 0)))
        return more


class ModelUsage(TokenUsage):
    """What the calls to one model add up to."""

    calls: int | None = Field(
        default=None, ge=0, description="Recorded calls, including failed ones. Null when the calls weren't recorded."
    )
    calls_missing_usage: int | None = Field(
        default=None,
        ge=0,
        description="Calls that may have used tokens but came back without a full input and output count.",
    )


class UsageByModel(BaseModel):
    """What one trial used, by model."""

    source: UsageSource = "model_calls"
    models: dict[str, ModelUsage] = Field(default_factory=dict, description="Usage by model name.")
    complete: bool = Field(
        default=True,
        description="False when the runner knows that a call or a count is missing. With source 'agent', the total "
        "in the agent's report doesn't have it either.",
    )
    runtime_sec: FiniteNonNegativeFloat | None = Field(
        default=None, description="Seconds from the start of the first call to the end of the last."
    )

    def as_evidence(self) -> EvidenceDescriptor:
        """What a runner adds to a trial's evidence under :data:`EVIDENCE_USAGE_BY_MODEL`."""
        return EvidenceDescriptor(kind="usage", format=EVIDENCE_FORMAT_JSON, data=self.model_dump(mode="json"))


class TraceLink(BaseModel):
    """Where to find a trial's trace."""

    format: str | None = Field(default=None, description="Trace format, such as 'otlp' or 'atif'.")
    path: str = Field(
        description="File that holds the trace, relative to the bundle unless it lies outside. 'trials.jsonl' means "
        "that the trace is in this trial's row of that file, under its evidence."
    )


class TrialUsage(BaseModel):
    """Tokens and time of one trial."""

    trial_id: str
    task_id: str
    status: AgentEvalTrialStatus
    source: UsageSource | None = Field(
        description="'model_calls' when the recorded model calls cover all of the tokens, 'agent' when some of them "
        "are only in the agent's own report. Null when the trial has neither."
    )
    complete: bool = Field(description="False when a count is missing, so the tokens may be too low.")
    tokens: TokenUsage
    models: dict[str, ModelUsage] = Field(description="The part of the tokens that is known by model.")
    unattributed: TokenUsage | None = Field(
        description="The rest of the tokens, which the agent reported without a model. Null when there are none."
    )
    runtime_sec: FiniteNonNegativeFloat | None = Field(
        description="Seconds that the agent or model worked on the trial. For NeMo Gym, from the start of the first "
        "recorded model call to the end of the last."
    )
    trace: TraceLink | None = Field(description="The trial's trace, or null when it has none.")


class RunUsage(BaseModel):
    """Contents of ``usage.json``: the tokens of every trial, and what they add up to."""

    version: Literal[1] = Field(default=1, description="Version of this file format.")
    run_id: str
    complete: bool = Field(description="False when a trial is missing or incomplete, so the totals may be too low.")
    missing_trials: int = Field(ge=0, description="Planned trials that left no result.")
    incomplete_trials: int = Field(ge=0, description="Trials with a missing count.")
    tokens: TokenUsage = Field(description="Total of every trial, including failed ones and retries.")
    models: dict[str, ModelUsage] = Field(description="The part of the total that is known by model.")
    unattributed: TokenUsage | None = Field(
        description="The rest of the total, which agents reported without a model. Null when there is none."
    )
    trials: list[TrialUsage]


def run_usage(result: AgentEvalResult) -> RunUsage | None:
    """Add up the tokens of ``result``, or return ``None`` when it scored saved trials again.

    The run that produced those trials already counts their tokens.
    """
    target = result.metadata.target
    if target is None or target.kind == "imported":
        return None
    trials = [_trial_usage(trial, target) for trial in result.trials]
    if (target.kind, target.name) == ("runner", "gym"):
        trials = _one_per_attempt(trials)
    total = TokenUsage()
    unattributed: TokenUsage | None = None
    models: dict[str, ModelUsage] = {}
    for trial in trials:
        total.add(trial.tokens)
        if trial.unattributed is not None:
            unattributed = unattributed or TokenUsage()
            unattributed.add(trial.unattributed)
        for name, usage in trial.models.items():
            models.setdefault(name, ModelUsage()).add(usage)
    missing = _missing_trials(result, target)
    incomplete = sum(not trial.complete for trial in trials)
    return RunUsage(
        run_id=result.run_id,
        complete=not missing and not incomplete,
        missing_trials=missing,
        incomplete_trials=incomplete,
        tokens=total,
        models=models,
        unattributed=unattributed,
        trials=trials,
    )


def _trial_usage(trial: AgentEvalTrial, target: RunnerInfo) -> TrialUsage:
    """Count a trial by its tokens by model or by the total its agent reported, whichever is higher.

    Both describe the same tokens, so they are never added together. Recording can miss a call and an agent can
    leave out some of its own, so the lower of the two is the one that is short. That holds for the input and for
    the output on their own, so each of them is compared by itself.
    """
    by_model = _usage_by_model(trial, target)
    # A call that never came back may have used tokens, and the agent can't know how many either.
    has_unknown_calls = any(usage.calls_missing_usage for usage in by_model.models.values())
    tokens = TokenUsage()
    for usage in by_model.models.values():
        tokens.add(usage)
    reported = TokenUsage.from_measurements(trial.measurements)
    more = reported.beyond(tokens)

    source: UsageSource | None = None
    complete = False
    unattributed: TokenUsage | None = None
    if by_model.models and not more.total_tokens:
        source = by_model.source
        complete = by_model.complete and not has_unknown_calls
    elif reported.total_tokens is not None:
        source = "agent"
        has_both_counts = reported.input_tokens is not None and reported.output_tokens is not None
        # The agent's total makes up for a call that the runner missed, but not for a gap in its own report.
        has_gap = by_model.source == "agent" and not by_model.complete
        complete = has_both_counts and not has_unknown_calls and not has_gap
        tokens.add(more)
        unattributed = more

    return TrialUsage(
        trial_id=trial.id,
        task_id=trial.task_id,
        status=trial.status,
        source=source,
        complete=complete,
        tokens=tokens,
        models=by_model.models,
        unattributed=unattributed,
        runtime_sec=trial.measurements.runtime_sec if by_model.runtime_sec is None else by_model.runtime_sec,
        trace=_trace_link(trial, target),
    )


def _usage_by_model(trial: AgentEvalTrial, target: RunnerInfo) -> UsageByModel:
    """The trial's tokens by model: what its runner kept, or the one call that a plain model answers."""
    kept = trial.get_evidence(EVIDENCE_USAGE_BY_MODEL)
    if kept is not None:
        return UsageByModel.model_validate(kept.data)
    if target.kind != "model":
        # A streamed reply that broke off or reported an error may only have the counts so far.
        return UsageByModel(source="agent", complete=not trial.metadata.get(STREAM_ERROR_KEY))
    usage = ModelUsage.from_measurements(trial.measurements)
    usage.calls = 1
    usage.calls_missing_usage = int(usage.input_tokens is None or usage.output_tokens is None)
    response = trial.output.response if trial.output is not None else None
    # A failed trial keeps no reply, only the name of the model that sent it.
    answered_by = response.get("model") if isinstance(response, Mapping) else trial.metadata.get(RESPONSE_MODEL_KEY)
    return UsageByModel(models={answered_by if isinstance(answered_by, str) and answered_by else target.name: usage})


def _trace_link(trial: AgentEvalTrial, target: RunnerInfo) -> TraceLink | None:
    trace = trial.get_evidence(EVIDENCE_TRACE)
    # The evaluator stores this placeholder when a model or agent sent no trace with its answer.
    if trace is None or trace.data == {"task_id": trial.task_id, "target": target.name}:
        return None
    return TraceLink(format=trace.format, path=trace.ref or INLINE_TRACE_PATH)


def _one_per_attempt(trials: Sequence[TrialUsage]) -> list[TrialUsage]:
    """Keep one trial of each Gym attempt. Gym can write two records for one, and both describe the same calls."""
    attempts: dict[str, TrialUsage] = {}
    for trial in trials:
        known = attempts.get(trial.trial_id)
        if known is None or (trial.tokens.total_tokens or 0) > (known.tokens.total_tokens or 0):
            attempts[trial.trial_id] = trial
    return list(attempts.values())


def _missing_trials(result: AgentEvalResult, target: RunnerInfo) -> int:
    """Planned repeats that left no trial. The evaluator already refuses a run in which a whole task has none."""
    repeats = target.config.get(_REPEATS_KEYS.get(target.name, ""))
    if not isinstance(repeats, int):
        return 0
    # Imported here because the Gym runtime imports this module.
    from nhx_evals_sdk.agent_eval.runtimes.gym.records import NG_ROLLOUT_INDEX

    done: defaultdict[str, set[int | str]] = defaultdict(set)
    for position, trial in enumerate(result.trials):
        # A Gym retry shares its rollout with the attempt it replaced. Every Harbor trial stands for itself.
        rollout = trial.metadata.get(NG_ROLLOUT_INDEX)
        done[trial.task_id].add(rollout if isinstance(rollout, int) else f"trial {position}")
    planned = Counter(task.id for task in result.tasks)
    return sum(max(0, count * repeats - len(done[task_id])) for task_id, count in planned.items())
