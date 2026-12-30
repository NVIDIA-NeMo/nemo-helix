# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""AgentEvaluator + FabricAgentRuntime candidate evaluator for optimizer studies."""

from __future__ import annotations

import copy
import json
import logging
import threading
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from nhx_evals_sdk.agent_eval.evaluator import AgentEvaluator
from nhx_evals_sdk.agent_eval.metrics import ToolArgumentMatchesInputMetric, ToolCallCountMetric
from nhx_evals_sdk.agent_eval.results import AgentEvalResult
from nhx_evals_sdk.agent_eval.runtimes.fabric.runtime import FabricAgentRuntime
from nhx_evals_sdk.agent_eval.scores import AgentEvalScoreStatus, AgentEvalTaskScore
from nhx_evals_sdk.agent_eval.tasks import AgentEvalRunConfig, AgentEvalTask
from nhx_evals_sdk.agent_eval.trials import AgentEvalTrialStatus
from nhx_evals_sdk.enums import ModelFormat
from nhx_evals_sdk.execution.values import EvaluationError
from nhx_evals_sdk.inference import TokenBudgetExhaustedError
from nhx_evals_sdk.metrics.protocol import Metric
from nhx_evals_sdk.metrics.tunable_rag_evaluator import TunableRagEvaluatorMetric
from nhx_evals_sdk.values.common import SecretRef
from nhx_evals_sdk.values.evidence import EVIDENCE_TRACE
from nhx_evals_sdk.values.models import Model
from nhx_evals_sdk.values.params import InferenceParams
from pydantic import ValidationError

from nemo_optimization.atif_metadata import build_atif_trial_tags
from nemo_optimization.candidate import CandidateEvaluationError, CandidateEvaluationResult, numeric_metric_value
from nemo_optimization.config_overlay import apply_suggestions

logger = logging.getLogger(__name__)
_MAX_LOGGED_DIAGNOSTIC_CHARS = 1_000
_COMPLETION_LIMITS = ("max_tokens", "max_completion_tokens")


class FabricCandidateEvaluator:
    """Run one candidate repetition through Fabric and reduce evaluator scores."""

    def __init__(
        self,
        *,
        payload: Mapping[str, Any],
        metric_names: Sequence[str],
        output_dir: Path,
        experiment_id: str,
    ) -> None:
        self._payload = copy.deepcopy(dict(payload))
        self._metric_names = tuple(metric_names)
        self._output_dir = output_dir
        self._experiment_id = experiment_id
        self._eval_config = _eval_config(payload)
        fabric_eval = self._eval_config.get("fabric") if isinstance(self._eval_config.get("fabric"), Mapping) else {}
        if self._eval_config.get("run_hook") is not None:
            raise CandidateEvaluationError(
                "eval.run_hook is no longer supported: declare MCP servers statically under mcp.servers and "
                "score any per-run audit with an evaluator."
            )
        self._fabric_base_dir = _optional_path(
            fabric_eval.get("base_dir") if isinstance(fabric_eval, Mapping) else None
        )
        self._timeout_s = int(fabric_eval.get("timeout_s", 600) if isinstance(fabric_eval, Mapping) else 600)
        self._capture_trajectory = bool(
            fabric_eval.get("capture_trajectory", True) if isinstance(fabric_eval, Mapping) else True
        )
        general = self._eval_config.get("general")
        general = general if isinstance(general, Mapping) else {}
        self._parallelism = int(general.get("max_concurrency", 4))
        self._trace_map: list[dict[str, Any]] = []
        self._trace_lock = threading.Lock()
        # Validate dataset/metrics once at construction so config errors fail before the study loop.
        build_agent_eval_tasks(self._payload)

    def evaluate(
        self,
        *,
        trial_number: int,
        suggestions: dict[str, Any],
        trial_overlay: dict[str, Any],
        rep: int,
    ) -> CandidateEvaluationResult:
        overlay_metadata = _trial_overlay_metadata(trial_overlay)
        # ``suggestions`` are Fabric dotted paths.
        trial_payload = apply_suggestions(self._payload, suggestions)
        # Rebuild tasks from the path-resolved payload so search-space paths under
        # eval.evaluators (and dataset settings) affect this trial's scoring.
        tasks = build_agent_eval_tasks(trial_payload)
        runtime = FabricAgentRuntime(
            config=_runtime_agent_config(trial_payload),
            base_dir=self._fabric_base_dir,
            work_root=self._trial_work_root(trial_number, rep),
            timeout_s=self._timeout_s,
            capture_trajectory=self._capture_trajectory,
            trajectory_extra={
                **build_atif_trial_tags(
                    experiment_id=self._experiment_id,
                    trial_number=trial_number,
                    rep=rep,
                ),
                **overlay_metadata,
            },
        )
        try:
            result = AgentEvaluator().run_sync(
                tasks=tasks,
                target=runtime,
                config=AgentEvalRunConfig(
                    work_dir=self._trial_output_dir(trial_number, rep),
                    parallelism=self._parallelism,
                    # Keep scoring the rest of the dataset when one metric raises;
                    # reduce_agent_eval_scores skips FAILED task scores.
                    fail_fast=False,
                ),
            )
        except EvaluationError as exc:
            if not isinstance(exc.__cause__, TokenBudgetExhaustedError):
                raise
            # A judge that ran out of tokens stops this evaluation even with
            # fail_fast=False. Fail the candidate so the study can try the next one.
            raise CandidateEvaluationError(str(exc)) from exc
        # ``run`` no longer stores the bundle; keep writing one per trial as before. No dashboard —
        # each trial bundle is intermediate evidence for the study, not something anyone opens.
        result.persist(write_dashboard=False)
        with self._trace_lock:
            self._record_traces(result, trial_number=trial_number, rep=rep, metadata=overlay_metadata)
            self._write_trace_map()
        runtime_failure = ""
        for trial in result.trials:
            if trial.status == AgentEvalTrialStatus.FAILED:
                runtime_failure = _bounded_diagnostics(
                    f"task={trial.task_id} error_type={trial.metadata.get('error_type')} "
                    f"error={trial.metadata.get('error')} timeout_s={self._timeout_s}"
                )
                logger.warning("Failed Fabric candidate trial: %s", runtime_failure)
        try:
            aggregate_metrics = reduce_agent_eval_scores(result.scores, self._metric_names)
        except CandidateEvaluationError as exc:
            if runtime_failure:
                raise CandidateEvaluationError(f"{exc} Last runtime failure: {runtime_failure}") from exc
            raise
        return CandidateEvaluationResult(
            aggregate_metrics=aggregate_metrics,
            scores=tuple(result.scores),
        )

    def _trial_work_root(self, trial_number: int, rep: int) -> Path:
        return self._output_dir / "evidence" / f"trial-{trial_number:03d}" / f"rep-{rep:03d}"

    def _trial_output_dir(self, trial_number: int, rep: int) -> Path:
        return self._output_dir / "agent_eval" / f"trial-{trial_number:03d}" / f"rep-{rep:03d}"

    def _record_traces(
        self,
        result: AgentEvalResult,
        *,
        trial_number: int,
        rep: int,
        metadata: Mapping[str, Any],
    ) -> None:
        for trial in result.trials:
            trace = trial.evidence.descriptors.get(EVIDENCE_TRACE) if trial.evidence is not None else None
            if trace is None:
                continue
            self._trace_map.append(
                {
                    "experiment_id": self._experiment_id,
                    "trial_number": trial_number,
                    "rep": rep,
                    "row_id": trial.task_id,
                    "task_id": trial.task_id,
                    "trial_id": trial.id,
                    "trace_ref": trace.ref,
                    "trace_format": trace.format,
                    **metadata,
                }
            )

    def _write_trace_map(self) -> None:
        if not self._trace_map:
            return
        path = self._output_dir / "trial_trace_map.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(self._trace_map, indent=2) + "\n", encoding="utf-8")


def build_agent_eval_tasks(payload: Mapping[str, Any]) -> list[AgentEvalTask]:
    eval_config = _eval_config(payload)
    rows = _load_dataset_rows(eval_config)
    metrics = _build_metrics(payload, eval_config)
    tasks: list[AgentEvalTask] = []
    for index, row in enumerate(rows):
        row_id = str(row.get("id", index))
        instruction = _row_instruction(row, row_id)
        answer = row.get("answer") or row.get("expected_answer") or row.get("reference") or row.get("label") or ""
        tasks.append(
            AgentEvalTask(
                id=row_id,
                intent=instruction,
                inputs={"instruction": instruction},
                reference={"answer": str(answer)},
                metrics=copy.deepcopy(metrics),
                metadata={"optimizer_dataset_index": index},
            )
        )
    return tasks


def _row_instruction(row: Mapping[str, Any], row_id: str) -> str:
    """Build the agent prompt for one dataset row.

    Prefer explicit instruction fields. Otherwise match the phishing-agent eval
    convention of ``subject\\n\\nbody`` when both are present.
    """
    for key in ("instruction", "question", "prompt"):
        value = row.get(key)
        if value is not None and str(value).strip():
            return str(value)

    subject = row.get("subject")
    body = row.get("body") if row.get("body") is not None else row.get("input")
    if subject is not None and str(subject).strip() and body is not None and str(body).strip():
        return f"{subject}\n\n{body}"
    if body is not None and str(body).strip():
        return str(body)

    raise CandidateEvaluationError(f"Dataset row {row_id!r} has no instruction/question/body/input.")


def reduce_agent_eval_scores(scores: Sequence[AgentEvalTaskScore], metric_names: Sequence[str]) -> dict[str, float]:
    """Reduce per-task metric scores into one float per study objective.

    Failed / incomplete task scores are skipped so a single bad dataset row does
    not fail the whole Optuna trial. The study still fails if a metric has no
    completed samples left to average.
    """
    reduced: dict[str, float] = {}
    for metric_name in metric_names:
        values: list[float] = []
        skipped = 0
        last_diagnostic = ""
        for score in scores:
            if score.status != AgentEvalScoreStatus.COMPLETED:
                skipped += 1
                last_diagnostic = _bounded_diagnostics(
                    f"task={score.task_id} metric={score.metric_type}: {score.diagnostics}"
                )
                logger.warning(
                    "Skipping non-completed agent-eval score for candidate reduction (metric=%s task=%s status=%s): %s",
                    score.metric_type,
                    score.task_id,
                    score.status,
                    _bounded_diagnostics(score.diagnostics),
                )
                continue
            for output in score.outputs:
                if output.name == metric_name:
                    values.append(numeric_metric_value(output.value, metric_name=metric_name))
        if not values:
            detail = f" ({skipped} non-completed score(s) skipped)" if skipped else ""
            if last_diagnostic:
                detail += f". Last score diagnostic: {last_diagnostic}"
            raise CandidateEvaluationError(f"Agent evaluation did not produce metric output {metric_name!r}{detail}.")
        if skipped:
            logger.info(
                "Averaged metric %r over %d completed sample(s) (%d skipped)",
                metric_name,
                len(values),
                skipped,
            )
        reduced[metric_name] = sum(values) / len(values)
    return reduced


def _bounded_diagnostics(diagnostics: object) -> str:
    """Render evaluator diagnostics without allowing unbounded log records."""

    rendered = str(diagnostics)
    if len(rendered) <= _MAX_LOGGED_DIAGNOSTIC_CHARS:
        return rendered
    suffix = "... [truncated]"
    return rendered[: _MAX_LOGGED_DIAGNOSTIC_CHARS - len(suffix)] + suffix


def _build_metrics(payload: Mapping[str, Any], eval_config: Mapping[str, Any]) -> list[Metric]:
    evaluators = eval_config.get("evaluators")
    if not isinstance(evaluators, Mapping) or not evaluators:
        raise CandidateEvaluationError("eval.evaluators must declare at least one evaluator.")
    metrics: list[Metric] = []
    for evaluator in evaluators.values():
        if not isinstance(evaluator, Mapping):
            continue
        evaluator_type = evaluator.get("_type") or evaluator.get("type")
        if evaluator_type in {"tunable_rag_evaluator", "tunable-rag-evaluator"}:
            metrics.append(_build_tunable_rag_metric(payload, evaluator))
        elif evaluator_type in {"tool_call_count", "tool-call-count"}:
            metrics.append(_build_tool_call_count_metric(evaluator))
        elif evaluator_type in {"tool_argument_matches_input", "tool-argument-matches-input"}:
            metrics.append(_build_tool_argument_matches_input_metric(evaluator))
        else:
            raise CandidateEvaluationError(f"Unsupported evaluator type for optimize trial path: {evaluator_type!r}")
    if not metrics:
        raise CandidateEvaluationError("No supported eval.evaluators were found.")
    return metrics


def _build_tool_argument_matches_input_metric(evaluator: Mapping[str, Any]) -> ToolArgumentMatchesInputMetric:
    tool_name = _required_tool_name(evaluator, "tool_argument_matches_input")
    fields = {key: evaluator[key] for key in ("argument", "input_key", "normalize") if key in evaluator}
    try:
        return ToolArgumentMatchesInputMetric(tool_name=tool_name, **fields)
    except ValidationError as exc:
        raise CandidateEvaluationError(f"tool_argument_matches_input evaluator is invalid: {exc}") from exc


def _required_tool_name(evaluator: Mapping[str, Any], evaluator_type: str) -> str:
    tool_name = evaluator.get("tool_name")
    if not isinstance(tool_name, str) or not tool_name.strip():
        raise CandidateEvaluationError(f"{evaluator_type} evaluator requires a non-empty tool_name.")
    return tool_name.strip()


def _build_tool_call_count_metric(evaluator: Mapping[str, Any]) -> ToolCallCountMetric:
    tool_name = _required_tool_name(evaluator, "tool_call_count")
    expected_calls = evaluator.get("expected_calls", 1)
    if isinstance(expected_calls, bool) or not isinstance(expected_calls, int):
        raise CandidateEvaluationError(
            f"tool_call_count evaluator expected_calls must be a non-negative integer, got {expected_calls!r}."
        )
    try:
        return ToolCallCountMetric(tool_name=tool_name, expected_calls=expected_calls)
    except ValidationError as exc:
        raise CandidateEvaluationError(
            f"tool_call_count evaluator expected_calls must be a non-negative integer: {exc}"
        ) from exc


def _build_tunable_rag_metric(payload: Mapping[str, Any], evaluator: Mapping[str, Any]) -> TunableRagEvaluatorMetric:
    llm_name = str(evaluator.get("llm_name") or evaluator.get("judge_model") or "default")
    model = _model_from_fabric(payload, llm_name)
    return TunableRagEvaluatorMetric(
        model=model,
        judge_llm_prompt=str(evaluator.get("judge_llm_prompt") or ""),
        default_scoring=bool(evaluator.get("default_scoring", True)),
        default_score_weights=dict(evaluator.get("default_score_weights") or {}),
        inference=_judge_inference(payload, llm_name, evaluator),
    )


def _judge_inference(
    payload: Mapping[str, Any], model_name: str, evaluator: Mapping[str, Any]
) -> InferenceParams | None:
    """Read the evaluator's inference settings, falling back to the judge model's completion limit."""
    raw = evaluator.get("inference")
    if raw is not None and not isinstance(raw, Mapping):
        raise CandidateEvaluationError(f"tunable_rag_evaluator inference must be a mapping, got {raw!r}.")
    settings = dict(raw or {})
    extra_body = settings.get("extra_body")
    if isinstance(extra_body, Mapping):
        # The client merges extra_body into the request, so a limit there is the evaluator's limit.
        # Move it up, or the request would also carry the model's limit or the metric's default.
        settings["extra_body"] = {key: value for key, value in extra_body.items() if key not in _COMPLETION_LIMITS}
        settings.update(_completion_limits(extra_body))
    try:
        inference = InferenceParams.model_validate(settings) if raw is not None else None
    except ValidationError as exc:
        raise CandidateEvaluationError(f"tunable_rag_evaluator inference is invalid: {exc}") from exc
    model_limits = _completion_limits(payload["models"][model_name])
    if _completion_limits(settings) or not model_limits:
        return inference
    try:
        # Validating also rejects a model that declares both limits.
        return InferenceParams.model_validate({**settings, **model_limits})
    except ValidationError as exc:
        raise CandidateEvaluationError(f"Judge model {model_name!r} completion limit is invalid: {exc}") from exc


def _completion_limits(settings: Mapping[str, Any]) -> dict[str, Any]:
    return {key: settings[key] for key in _COMPLETION_LIMITS if settings.get(key) is not None}


def _model_from_fabric(payload: Mapping[str, Any], model_name: str) -> Model:
    models = payload.get("models")
    if not isinstance(models, Mapping):
        raise CandidateEvaluationError("Fabric payload must declare models for tunable_rag_evaluator.")
    raw = models.get(model_name)
    if not isinstance(raw, Mapping):
        raise CandidateEvaluationError(f"Judge model {model_name!r} not found under payload.models.")

    provider = str(raw.get("provider") or "openai").lower()
    if provider in {"openai", "nvidia"}:
        model_format = ModelFormat.OPEN_AI
    elif provider in {"nim", "nvidia_nim"}:
        model_format = ModelFormat.NVIDIA_NIM
    elif provider == "llama_stack":
        model_format = ModelFormat.LLAMA_STACK
    else:
        raise CandidateEvaluationError(
            f"Judge model {model_name!r} has unsupported provider {provider!r}. "
            "Expected one of: openai, nvidia, nim, llama_stack."
        )
    model_id = str(raw.get("model") or raw.get("model_name") or model_name)
    url = str(raw.get("url") or raw.get("base_url") or "")
    if not url:
        raise CandidateEvaluationError(f"Judge model {model_name!r} must declare 'url' or 'base_url'.")
    secret_ref = raw.get("api_key_secret") or raw.get("api_key_env")
    if secret_ref is not None and not isinstance(secret_ref, str):
        raise CandidateEvaluationError(f"Judge model {model_name!r} api_key_secret/api_key_env must be a string.")
    return Model(
        url=url,
        name=model_id,
        format=model_format,
        api_key_secret=SecretRef(root=secret_ref) if secret_ref else None,
    )


def _load_dataset_rows(eval_config: Mapping[str, Any]) -> list[dict[str, Any]]:
    dataset = eval_config.get("general", {}).get("dataset") if isinstance(eval_config.get("general"), Mapping) else None
    path = _dataset_path(dataset)
    payload = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(payload, list):
        raise CandidateEvaluationError(f"Dataset must be a JSON list of rows: {path}")
    rows = [row for row in payload if isinstance(row, dict)]
    if len(rows) != len(payload):
        raise CandidateEvaluationError(f"Dataset contains non-object rows: {path}")
    if not rows:
        raise CandidateEvaluationError(f"Dataset is empty: {path}")
    return rows


def _dataset_path(dataset: Any) -> Path:
    if isinstance(dataset, str):
        return Path(dataset).expanduser()
    if isinstance(dataset, Mapping):
        file_path = dataset.get("file_path") or dataset.get("path")
        if isinstance(file_path, str):
            return Path(file_path).expanduser()
    raise CandidateEvaluationError("eval.general.dataset must be a path string or mapping with file_path.")


def _eval_config(payload: Mapping[str, Any]) -> Mapping[str, Any]:
    eval_config = payload.get("eval")
    if not isinstance(eval_config, Mapping):
        raise CandidateEvaluationError("Fabric optimize payload must include an eval mapping for real trial execution.")
    return eval_config


def _trial_overlay_metadata(trial_overlay: Mapping[str, Any] | None) -> dict[str, Any]:
    if not isinstance(trial_overlay, Mapping):
        return {}
    metadata = trial_overlay.get("metadata")
    if not isinstance(metadata, Mapping):
        return {}
    return {str(key): value for key, value in metadata.items()}


def _runtime_agent_config(config: Mapping[str, Any]) -> dict[str, Any]:
    runtime_config = copy.deepcopy(dict(config))
    runtime_config.pop("eval", None)
    runtime_config.pop("optimizer", None)
    resolve_mcp_server_paths(runtime_config, root=Path.cwd())
    return runtime_config


def resolve_mcp_server_paths(config: dict[str, Any], *, root: Path) -> None:
    """Make bundle-relative stdio MCP server paths absolute, in place."""
    mcp = config.get("mcp")
    servers = mcp.get("servers") if isinstance(mcp, Mapping) else None
    if not isinstance(servers, Mapping):
        return
    for server in servers.values():
        if not isinstance(server, dict) or server.get("transport") != "stdio":
            continue
        url = server.get("url")
        if isinstance(url, str) and _is_bundle_file(url, root):
            server["url"] = str((root / url).resolve())
        args = server.get("args")
        if isinstance(args, list):
            server["args"] = [
                str((root / arg).resolve()) if isinstance(arg, str) and _is_bundle_file(arg, root) else arg
                for arg in args
            ]


def _is_bundle_file(value: str, root: Path) -> bool:
    return bool(value) and not value.startswith("-") and not Path(value).is_absolute() and (root / value).is_file()


def _optional_path(value: Any) -> Path | None:
    return Path(value).expanduser() if isinstance(value, str) and value else None


FabricTrialEvaluator = FabricCandidateEvaluator

__all__ = [
    "FabricCandidateEvaluator",
    "FabricTrialEvaluator",
    "_build_metrics",
    "_model_from_fabric",
    "build_agent_eval_tasks",
    "reduce_agent_eval_scores",
    "resolve_mcp_server_paths",
]
