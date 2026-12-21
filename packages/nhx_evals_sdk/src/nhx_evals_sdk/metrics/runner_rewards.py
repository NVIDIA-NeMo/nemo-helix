# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Runtime metrics that surface a runner's own reward.

These live here rather than beside their runners because a built-in metric subclasses
``MetricBase``, which drags the dataset-schema stack (jinja2, jsonschema) with it. The Harbor
runtime is on the optimizer's light import path — see
``test_agent_eval_import_does_not_pull_the_execution_stack`` — so defining them there would make
every consumer of that module pay for machinery these metrics do not use. The runner modules
re-export them lazily, so ``from ...harbor.runtime import HarborRewardMetric`` still works.
"""

from collections.abc import Mapping
from typing import Literal

from nhx_evals_sdk.agent_eval.reward_keys import (
    GYM_COUNT_AS_ZERO_KEY,
    GYM_REWARD_COMPONENTS_KEY,
    REWARD_DETAILS_KEY,
    HarborRewardValueRejection,
    ParsedHarborRewards,
    finite_reward,
    reward_key_rejection,
    validate_reward_key,
)
from nhx_evals_sdk.enums import MetricType
from nhx_evals_sdk.metrics.protocol import (
    MetricDiagnostic,
    MetricInput,
    MetricOutput,
    MetricOutputSpec,
    MetricResult,
)
from nhx_evals_sdk.values.metrics import MetricBase
from nhx_evals_sdk.values.protocol import OUTPUT_DETAIL, REASON_DETAIL, ContinuousScore
from pydantic import Field, field_validator

__all__ = ["GymRewardMetric", "HarborRewardMetric"]


class GymRewardMetric(MetricBase):
    """Score the Gym verifier reward stamped onto trial metadata.

    The Gym analogue of :class:`HarborRewardMetric`: reads the per-trial ``reward`` off the
    candidate metadata (populated by ``GymAgentTaskRunner``); a trial with no reward is left
    **unscored** (``None`` → ``nan``), excluded from the mean and surfaced as ``nan_count`` rather
    than counted as a spurious ``0.0``. Gym's explicit count_as_zero policy contributes a
    metric zero while keeping the failed trial's parsed reward absent.

    A multi-reward resources-server also returns per-objective ``reward_components``. Each one named in
    ``reward_components`` is emitted as an optional score of its own, omitted on a trial that did not
    report it. Gym runners fill the names from the components found in the trials, so a task built with
    a plain ``GymRewardMetric()`` reports them too.
    """

    type: Literal[MetricType.GYM_REWARD] = MetricType.GYM_REWARD
    output_name: str = Field(
        default="reward", description="Name of the emitted score, read from the trial's `reward` metadata."
    )
    reward_components: tuple[str, ...] = Field(
        default=(),
        description="Reward components to emit as optional scores, read from the trial's `reward_components` "
        "metadata (a multi-reward resources-server's per-objective scores). Gym runners add the components found "
        "in the trials, so set this only to rescore saved trials without a runner.",
    )

    @field_validator("reward_components")
    @classmethod
    def _component_names_are_safe(cls, names: tuple[str, ...]) -> tuple[str, ...]:
        # Every name becomes a declared output, so a reserved `<name>.pass@k` would collide with the
        # SDK's aggregate names; fail at construction rather than after the run.
        for name in names:
            rejection = reward_key_rejection(name)
            if rejection is not None:
                raise ValueError(f"invalid Gym reward component name {name!r}: {rejection}")
        if len(set(names)) != len(names):
            raise ValueError("Gym reward component names must be unique")
        return names

    def _component_names(self) -> tuple[str, ...]:
        # A component named like the primary output would declare it twice; the primary wins.
        return tuple(name for name in self.reward_components if name != self.output_name)

    def output_spec(self) -> list[MetricOutputSpec]:
        return [
            MetricOutputSpec.continuous_score(self.output_name),
            *(MetricOutputSpec.continuous_score(name, required=False) for name in self._component_names()),
        ]

    async def compute_scores(self, input: MetricInput) -> MetricResult:
        reward = input.candidate.metadata.get("reward")
        if reward is None and input.candidate.metadata.get(GYM_COUNT_AS_ZERO_KEY) is True:
            reward = 0.0
        value = float(reward) if reward is not None else float("nan")
        outputs = [MetricOutput(name=self.output_name, value=value)]
        components = input.candidate.metadata.get(GYM_REWARD_COMPONENTS_KEY)
        if isinstance(components, Mapping):
            for name in self._component_names():
                component = finite_reward(components.get(name))
                if component is not None:
                    outputs.append(MetricOutput(name=name, value=component))
        return MetricResult(outputs=outputs)


class HarborRewardMetric(MetricBase):
    """Convert one task's Harbor verifier reward mapping into SDK scores.

    The primary reward is always emitted, preserving Harbor's accepted zero
    fallback. Finalized secondary rewards are optional and are omitted when the
    verifier did not provide a usable finite number.

    On a Harbor task this metric is a placeholder. A Harbor runner (``HarborAgentTaskRunner``,
    ``run_harbor_eval``, or a platform job) replaces it with one whose ``output_name`` is
    ``HarborRuntimeConfig.reward_key``; ``description`` and ``labels`` are not kept, and
    ``reward_keys`` are merged with keys found in the trials. Only when saved trials are rescored
    with ``AgentEvaluator.run(tasks, trials)`` and no runner is the task's metric used as is.
    Set ``reward_key`` on ``HarborRuntimeConfig`` to choose the primary reward.
    """

    type: Literal[MetricType.HARBOR_REWARD] = MetricType.HARBOR_REWARD
    output_name: str = Field(
        default="reward",
        description="Name of the emitted score, read from the trial's `reward` metadata. Harbor "
        "runners replace it with `HarborRuntimeConfig.reward_key`.",
    )
    reward_keys: tuple[str, ...] = Field(
        default=(), description="Finalized task-local Harbor reward keys, including the primary output."
    )

    @field_validator("output_name", "reward_keys")
    @classmethod
    def _names_are_safe(cls, value: str | tuple[str, ...]) -> str | tuple[str, ...]:
        # Every name here becomes a declared output. A reserved ``<name>.pass@k`` or malformed name
        # would collide with the SDK's aggregate names; fail at construction, not after the run.
        for name in (value,) if isinstance(value, str) else value:
            validate_reward_key(name)
        return value

    def _ordered_keys(self) -> tuple[str, ...]:
        secondary = sorted(set(self.reward_keys) - {self.output_name})
        return (self.output_name, *secondary)

    def output_spec(self) -> list[MetricOutputSpec]:
        return [
            MetricOutputSpec(
                name=key,
                value_schema=ContinuousScore,
                required=(key == self.output_name),
            )
            for key in self._ordered_keys()
        ]

    async def compute_scores(self, input: MetricInput) -> MetricResult:
        metadata = input.candidate.metadata
        # One defensive parse of the envelope the adapter wrote: `values` are finite floats and the
        # reasons are known literals, whatever a hand-built metadata dict happened to contain.
        rewards = ParsedHarborRewards.from_metadata(metadata)
        # The raw mapping, kept only to tell a reward that was never emitted from one that was and
        # is unusable -- a distinction the parse deliberately collapses.
        raw_details = metadata.get(REWARD_DETAILS_KEY)
        raw_details = raw_details if isinstance(raw_details, Mapping) else {}

        outputs: list[MetricOutput] = []
        diagnostics: list[MetricDiagnostic] = []
        for key in self._ordered_keys():
            is_primary = key == self.output_name
            # The primary is read from `reward`, not `reward_details`: `output_name` is the
            # runner's `reward_key`, which a metric built independently need not share.
            raw = metadata.get("reward") if is_primary else raw_details.get(key)
            value = finite_reward(raw) if is_primary else rewards.values.get(key)
            if value is not None:
                outputs.append(MetricOutput(name=key, value=value))
                continue
            diagnostics.append(_missing_reward_diagnostic(key, raw, rewards.rejected_by_key))
            if is_primary:
                # Required output: an unusable primary still scores, preserving Harbor's zero.
                outputs.append(MetricOutput(name=key, value=0.0))

        diagnostics.extend(
            MetricDiagnostic(
                message="Harbor reward entry was rejected",
                details={OUTPUT_DETAIL: None, REASON_DETAIL: reason},
            )
            for reason in rewards.rejected_entries
        )
        return MetricResult(outputs=outputs, diagnostics=diagnostics)


def _missing_reward_diagnostic(
    key: str,
    raw: object,
    rejected_by_key: Mapping[str, HarborRewardValueRejection],
) -> MetricDiagnostic:
    """Say why one declared reward produced no score.

    The adapter's own classification when it recorded one; otherwise ``absent`` (nothing was
    emitted under this name) or ``unusable`` (something was, but it is not a finite number) --
    the only reading left for metadata a caller built by hand.
    """
    reason: str = rejected_by_key.get(key) or ("absent" if raw is None else "unusable")
    return MetricDiagnostic(
        message=f"Harbor reward {key!r} was not measured",
        details={OUTPUT_DETAIL: key, REASON_DETAIL: reason},
    )
