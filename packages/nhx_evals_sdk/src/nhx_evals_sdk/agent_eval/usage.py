# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Token usage of a finished run, saved as ``usage.json`` beside its results.

The counts come from what the run already kept: the model calls its runner recorded, or the total its agent
reported. The file holds counts, times, model names and IDs, never a prompt, an answer or tool output.
"""

from __future__ import annotations

from collections import defaultdict
from typing import Literal, Self

from nhx_evals_sdk.agent_eval.results import AgentEvalResult
from nhx_evals_sdk.agent_eval.trials import (
    AgentEvalTrial,
    AgentEvalTrialStatus,
    FiniteNonNegativeFloat,
    NonNegativeTokenCount,
    TrialMeasurements,
)
from nhx_evals_sdk.values.evidence import EVIDENCE_TRACE
from pydantic import BaseModel, Field, computed_field

#: Evidence key under which a runner keeps the tokens of one trial by model, as :class:`UsageByModel`.
EVIDENCE_USAGE_BY_MODEL = "usage_by_model"
#: :attr:`TraceLink.path` of a trace that is stored in the trial's own row instead of a file.
INLINE_TRACE_PATH = "trials.jsonl"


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
    """What the recorded calls to one model add up to."""

    calls: int = Field(default=0, ge=0, description="Recorded calls, including failed ones.")
    calls_missing_usage: int = Field(
        default=0,
        ge=0,
        description="Calls that may have used tokens but came back without a full input and output count.",
    )


class UsageByModel(BaseModel):
    """What the model calls recorded for one trial add up to."""

    models: dict[str, ModelUsage] = Field(default_factory=dict, description="Usage by model name.")
    complete: bool = Field(default=True, description="False when the runner knows that it missed a call.")
    runtime_sec: FiniteNonNegativeFloat | None = Field(
        default=None, description="Seconds from the start of the first call to the end of the last."
    )


class TraceLink(BaseModel):
    """Where to find a trial's trace."""

    format: str | None = Field(default=None, description="Trace format, 'otlp' or 'atif'.")
    path: str = Field(
        description="File that holds the trace, relative to the bundle unless it lies outside. 'trials.jsonl' means "
        "that the trace is in this trial's row of that file, under its evidence."
    )


class TrialUsage(BaseModel):
    """Tokens and time of one trial."""

    trial_id: str
    task_id: str
    status: AgentEvalTrialStatus
    source: Literal["model_calls", "agent"] | None = Field(
        description="'model_calls' when the recorded model calls cover all of the tokens, 'agent' when the agent "
        "reported more than they add up to. Null when the trial has neither."
    )
    complete: bool = Field(description="False when a count is missing, so the tokens may be too low.")
    tokens: TokenUsage
    models: dict[str, ModelUsage] = Field(description="The part of the tokens that is known by model.")
    unattributed: TokenUsage | None = Field(
        description="The rest of the tokens, which only the agent reported. Null when all of them are known by model."
    )
    runtime_sec: FiniteNonNegativeFloat | None = Field(
        description="Seconds from the start of the first recorded model call to the end of the last."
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
        description="The rest of the total, which only the agent reported. Null when all of it is known by model."
    )
    trials: list[TrialUsage]


def run_usage(result: AgentEvalResult) -> RunUsage | None:
    """Add up the tokens of ``result``, or return ``None`` when a run like it has no usage file.

    Only NeMo Gym runs have one so far. A run that scores saved trials again never has one: the run that
    produced the trials already counts their tokens.
    """
    target = result.metadata.target
    if target is None or (target.kind, target.name) != ("runner", "gym"):
        return None
    attempts: dict[str, TrialUsage] = {}
    for trial in result.trials:
        usage = _trial_usage(trial)
        known = attempts.get(trial.id)
        # Gym can write two records for one attempt. Both describe the same calls, so only one of them counts.
        if known is None or (usage.tokens.total_tokens or 0) > (known.tokens.total_tokens or 0):
            attempts[trial.id] = usage
    trials = list(attempts.values())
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
    missing = _missing_rollouts(result, target.config.get("num_repeats"))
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


def _trial_usage(trial: AgentEvalTrial) -> TrialUsage:
    """Count a trial by its recorded model calls or by the total its agent reported, whichever is higher.

    Both describe the same tokens, so they are never added together. Recording can miss a call and an agent can
    leave out some of its own, so the lower of the two is the one that is short. That holds for the input and for
    the output on their own, so each of them is compared by itself.
    """
    recorded = trial.get_evidence(EVIDENCE_USAGE_BY_MODEL)
    calls = UsageByModel() if recorded is None else UsageByModel.model_validate(recorded.data)
    # A call that never came back may have used tokens, and the agent can't know how many either.
    has_unknown_calls = any(usage.calls_missing_usage for usage in calls.models.values())
    tokens = TokenUsage()
    for usage in calls.models.values():
        tokens.add(usage)
    reported = TokenUsage.from_measurements(trial.measurements)
    more = reported.beyond(tokens)

    source: Literal["model_calls", "agent"] | None = None
    complete = False
    if calls.models and not more.total_tokens:
        source = "model_calls"
        complete = calls.complete and not has_unknown_calls
    elif reported.total_tokens is not None:
        source = "agent"
        has_both_counts = reported.input_tokens is not None and reported.output_tokens is not None
        complete = has_both_counts and not has_unknown_calls
        tokens.add(more)

    trace = trial.get_evidence(EVIDENCE_TRACE)
    return TrialUsage(
        trial_id=trial.id,
        task_id=trial.task_id,
        status=trial.status,
        source=source,
        complete=complete,
        tokens=tokens,
        models=calls.models,
        unattributed=more if source == "agent" else None,
        runtime_sec=calls.runtime_sec,
        trace=None if trace is None else TraceLink(format=trace.format, path=trace.ref or INLINE_TRACE_PATH),
    )


def _missing_rollouts(result: AgentEvalResult, repeats: object) -> int:
    """Planned Gym rollouts that left no trial. A retry shares its rollout with the attempt it replaced."""
    # Imported here because the Gym runtime imports this module.
    from nhx_evals_sdk.agent_eval.runtimes.gym.records import NG_ROLLOUT_INDEX

    if not isinstance(repeats, int):
        return 0
    rollouts: defaultdict[str, set[int | str]] = defaultdict(set)
    for trial in result.trials:
        index = trial.metadata.get(NG_ROLLOUT_INDEX)
        rollouts[trial.task_id].add(index if isinstance(index, int) else trial.id)
    return sum(max(0, repeats - len(rollouts[task.id])) for task in result.tasks)
