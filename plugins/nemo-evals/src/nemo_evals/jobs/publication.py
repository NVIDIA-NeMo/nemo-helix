# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Publish a finished evaluation run to Intake, when the spec asked for it.

Covers both shapes: ``publish_agent_eval_result`` for an agent-eval run, and
``publish_row_eval_result`` for a dataset-driven one, which is adapted to the same
``AgentEvalResult`` shape first (see ``intake.row_adapter``).

``publish_to_intake`` is deliberately not a side effect of ``AgentEvaluator.run()``:
optionality is structural, you call it or you don't. ``spec.publication.intake`` keeps that shape —
absent means no publish, and nothing here runs — while giving the job API a way to request it, which
is what Studio needs to get evaluation runs into Experiments.

``run`` is synchronous and the publisher is async, so the call goes through the same
``run_with_isolated_async_client`` bridge ``result_persistence`` uses for the entity write.
"""

from __future__ import annotations

import logging
import secrets
import time
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from typing import Any

from nemo_evals.intake.mapping import session_id_for
from nemo_evals.intake.publish import PublishError, PublishReport, publish_to_intake
from nemo_evals.intake.row_adapter import RowIdentityError, row_result_to_agent_eval_result, trial_identities
from nemo_evals.jobs.agent_spec import Target, target_agent_identity
from nemo_evals.jobs.publication_spec import IntakePublicationSpec, RowIntakePublicationSpec
from nemo_evals.jobs.utils import run_with_isolated_async_client
from nemo_helix_plugin.agents.eval_headers import (
    EVAL_SESSION_HEADER,
    EVAL_TEST_CASE_HEADER,
    EVAL_WORKSPACE_HEADER,
    EVALUATION_HEADER,
    encode_eval_header,
)
from nemo_helix_plugin.client.errors import NemoClientError, UnprocessableEntityError
from nemo_helix_plugin.intake.client import AsyncIntakeClient
from nemo_helix_plugin.intake.types import EvaluationPatchRequest
from nemo_helix_plugin.job_context import JobContext
from nemo_helix_plugin.jobs.schemas import HelixJobStatus
from nhx_evals_sdk.agent_eval.results import AgentEvalResult
from nhx_evals_sdk.values import Model
from nhx_evals_sdk.values.agents import AgentBase
from nhx_evals_sdk.values.multi_metric_results import BenchmarkEvaluationResult
from nhx_evals_sdk.values.results import EvaluationResult
from pydantic import AliasChoices, BaseModel, ConfigDict, Field

logger = logging.getLogger(__name__)

#: Evaluation metadata keys carrying how long the run took and how long publishing it took, both as
#: string-encoded seconds (the API takes ``dict[str, str]``). Two keys rather than one ``duration``
#: because a reader cannot tell which of the two a single key means.
EVAL_DURATION_KEY = "eval_duration_sec"
PUBLISH_DURATION_KEY = "publish_duration_sec"

TAGGING_RUN_ID_FILE_NAME = "tagging-run-id"


class PublicationOutcome(BaseModel):
    """What publication did, as reported in the job output.

    Deliberately not ``PublishReport``: that is the publisher's internal shape. This is the public
    contract, so it carries only what the job API reports and omits the rest.
    """

    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    status: HelixJobStatus = Field(
        description="Platform job status vocabulary: COMPLETED when everything published, ERROR "
        "otherwise. Only those two are ever emitted here.",
    )
    # Job outputs are stored and re-validated later (the task-set controller reads them back), so
    # outputs written before the rename — which say ``evaluation_id`` — must still parse.
    evaluation_name: str = Field(
        validation_alias=AliasChoices("evaluation_name", "evaluation_id"),
        description="Name of the Evaluation the results were published under.",
    )
    trial_count: int = Field(default=0, description="Trials actually published (partial on failure).")
    evaluator_result_count: int = Field(default=0, description="Evaluator-result rows written.")
    skipped: list[str] = Field(
        default_factory=list,
        description="Score outputs Intake cannot represent, as 'trial_id: name (reason)'.",
    )
    error: str | None = Field(default=None, description="Why publication failed; absent on success.")


class PublicationFailedError(RuntimeError):
    """Publication failed and the spec marked it required, so the job fails with it.

    Carries the outcome so the caller can still report what landed before the failure.
    """

    def __init__(self, outcome: PublicationOutcome) -> None:
        super().__init__(outcome.error or "publication failed")
        self.outcome = outcome


def _skipped_lines(report: PublishReport) -> list[str]:
    return [f"{item.trial_id}: {item.name} ({item.reason})" for item in report.skipped]


def _completed(evaluation_name: str, report: PublishReport) -> PublicationOutcome:
    return PublicationOutcome(
        status=HelixJobStatus.COMPLETED,
        evaluation_name=evaluation_name,
        trial_count=report.trial_count,
        evaluator_result_count=report.evaluator_result_count,
        skipped=_skipped_lines(report),
    )


def _failed(evaluation_name: str, error: str, report: PublishReport | None) -> PublicationOutcome:
    return PublicationOutcome(
        status=HelixJobStatus.ERROR,
        evaluation_name=evaluation_name,
        trial_count=report.trial_count if report is not None else 0,
        evaluator_result_count=report.evaluator_result_count if report is not None else 0,
        skipped=_skipped_lines(report) if report is not None else [],
        error=error,
    )


def _eval_duration_sec(result: AgentEvalResult) -> float | None:
    """Wall-clock seconds the run itself took, or ``None`` when it cannot be known."""
    if result.metadata.duration_sec is not None:
        return result.metadata.duration_sec
    if result.metadata.started_at is not None:
        # A row-eval result carries only a start time (see ``intake.row_adapter``), so its length is
        # measured here instead. Call this before publishing, not after, or the run duration swallows
        # the publish it is meant to be reported alongside. It still slightly overcounts: it covers
        # persisting the bundle between the run finishing and this call.
        return (datetime.now(UTC) - result.metadata.started_at).total_seconds()
    return None


async def _record_publication_metadata(
    intake: AsyncIntakeClient,
    *,
    report: PublishReport,
    job_uid: str | None,
    eval_duration_sec: float | None,
    publish_duration_sec: float,
) -> None:
    """Merge only this run's fields into the Evaluation checked before ingest."""
    metadata = {PUBLISH_DURATION_KEY: f"{publish_duration_sec:.1f}"}
    if job_uid:
        # Multiple jobs can publish here. The UUID describes only this run's trial sessions.
        metadata["job_id"] = job_uid
        metadata["agent_eval_run_id"] = report.run_id
    if eval_duration_sec is not None:
        metadata[EVAL_DURATION_KEY] = f"{eval_duration_sec:.1f}"
    await intake.patch_evaluation(
        name=report.evaluation_name,
        workspace=report.workspace,
        body=EvaluationPatchRequest(expected_id=report.evaluation_id, metadata_updates=metadata),
    )


async def _publish(
    result: AgentEvalResult,
    *,
    intake: AsyncIntakeClient,
    spec: IntakePublicationSpec,
    workspace: str,
    agent_name: str,
    model_name: str | None,
    job_uid: str | None,
    record_durations: bool = True,
    usage_superseded_by_gateway: bool = False,
) -> PublishReport:
    """Publish the result, then record metadata unless the taskset controller owns it."""
    # Measured before the publish so the two durations stay disjoint — for a result that carries only
    # a start time, reading this afterwards would fold the whole publish into the run's own length.
    eval_duration_sec = _eval_duration_sec(result)
    # publish_to_intake checks that the Evaluation exists before ingesting any trial.
    publish_started = time.monotonic()
    report = await publish_to_intake(
        result,
        client=intake,
        evaluation_name=spec.evaluation_name,
        workspace=workspace,
        agent_name=agent_name,
        agent_version=spec.agent_version,
        model_name=model_name,
        max_otlp_request_bytes=spec.max_otlp_request_bytes,
        usage_superseded_by_gateway=usage_superseded_by_gateway,
    )
    publish_duration_sec = time.monotonic() - publish_started
    if not record_durations:
        return report
    try:
        await _record_publication_metadata(
            intake,
            report=report,
            job_uid=job_uid,
            eval_duration_sec=eval_duration_sec,
            publish_duration_sec=publish_duration_sec,
        )
    except UnprocessableEntityError:
        # An older Intake rejects the new fields. A replacement PATCH could overwrite another Evaluation.
        logger.warning(
            "Published run %r but Intake rejected the metadata update for evaluation %r (HTTP 422). "
            "Check that Intake supports expected_id and metadata_updates before publishing again.",
            report.run_id,
            report.evaluation_name,
            exc_info=True,
        )
    except Exception:
        # The metadata is informational, and the publish already succeeded. Every caller-side
        # handler turns an exception here into a failed job (and a raise when `required`), so letting
        # one escape would report a successful publish as a failure.
        logger.warning(
            "Published to Intake but could not record metadata on evaluation %r",
            spec.evaluation_name,
            exc_info=True,
        )
    return report


def publish_agent_eval_result(
    result: AgentEvalResult,
    *,
    spec: IntakePublicationSpec,
    target: Target | Model | AgentBase | None,
    workspace: str,
    intake: AsyncIntakeClient | None,
    job_uid: str | None = None,
    record_durations: bool = True,
    usage_superseded_by_gateway: bool = False,
) -> PublicationOutcome:
    """Publish a finished run to Intake and describe what happened.

    Raises :class:`PublicationFailedError` when publication fails and ``spec.required`` is set;
    otherwise returns a failed outcome for the job output. Either way the result bundle has already
    been saved by the caller, so nothing is lost — a failure costs a re-publish, not a re-run.

    When supplied, ``job_uid`` links the published run to the platform job via the Evaluation's
    ``agent_eval_run_id`` and ``job_id`` metadata fields.
    ``record_durations=False`` leaves all metadata to the taskset controller because multiple
    task jobs publish to the same Evaluation.

    ``usage_superseded_by_gateway`` says the Inference Gateway recorded the run's model calls in each trial's
    session, so each published trace is marked for Intake to count the gateway's usage instead of its own.
    """
    derived_agent_name, model_name = target_agent_identity(target)
    # Spec validation guarantees one of these is set (see `_require_resolvable_publication_identity`).
    agent_name = spec.agent_name or derived_agent_name or ""

    def fail(error: str, report: PublishReport | None = None) -> PublicationOutcome:
        outcome = _failed(spec.evaluation_name, error, report)
        if spec.required:
            raise PublicationFailedError(outcome)
        logger.warning(
            "Publication to Intake failed for evaluation %r but was not required; continuing: %s",
            spec.evaluation_name,
            error,
        )
        return outcome

    if intake is None:
        return fail("No platform client available for platformless run; cannot publish with Intake.")

    logger.info(
        "Publishing %d trial(s) to Intake under evaluation %r in workspace %r",
        len(result.trials),
        spec.evaluation_name,
        workspace,
    )
    try:
        report = run_with_isolated_async_client(
            intake,
            lambda cloned_intake: _publish(
                result,
                intake=cloned_intake,
                spec=spec,
                workspace=workspace,
                agent_name=agent_name,
                model_name=model_name,
                job_uid=job_uid,
                record_durations=record_durations,
                usage_superseded_by_gateway=usage_superseded_by_gateway,
            ),
        )
    except PublishError as error:
        return fail(str(error), error.report)
    except NemoClientError as error:
        return fail(f"{type(error).__name__}: {error}")
    except Exception as error:
        # `required=False` promises the evaluation survives a failed publish. Letting an unforeseen
        # error escape would break that promise for exactly the failures nobody anticipated, so the
        # catch-all is the point rather than an oversight. Logged with a traceback because, unlike
        # the handlers above, there is no known cause to report.
        logger.exception("Unexpected error publishing to Intake for evaluation %r", spec.evaluation_name)
        return fail(f"Unexpected {type(error).__name__}: {error}")

    logger.info(
        "Published %d trial(s) and %d evaluator result(s) to Intake under evaluation %r",
        report.trial_count,
        report.evaluator_result_count,
        spec.evaluation_name,
    )
    return _completed(spec.evaluation_name, report)


def publish_row_eval_result(
    result: EvaluationResult | BenchmarkEvaluationResult,
    *,
    spec: RowIntakePublicationSpec,
    target: Model | AgentBase | None,
    run_id: str | None,
    started_at: datetime,
    workspace: str,
    intake: AsyncIntakeClient | None,
) -> PublicationOutcome:
    """Publish a finished dataset-driven run to Intake and describe what happened.

    Adapts the row result to the shape the publisher consumes, then hands off to
    :func:`publish_agent_eval_result` — the failure semantics, the outcome shape, and the
    ``required`` behaviour are all the same.

    ``run_id`` comes from the job id and may be ``None`` for in-process calls. Unlike agent eval, whose
    result always carries a generated run id, a row result has none, so there is nothing stable to key
    published sessions on and the run cannot be published.
    """
    if run_id is None:
        error = "No job id to publish under; a dataset-driven evaluation takes its run identity from the job."
        outcome = _failed(spec.evaluation_name, error, None)
        if spec.required:
            raise PublicationFailedError(outcome)
        logger.warning("Publication to Intake failed for evaluation %r: %s", spec.evaluation_name, error)
        return outcome

    try:
        adapted = row_result_to_agent_eval_result(
            result,
            run_id=run_id,
            started_at=started_at,
            test_case_id_field=spec.test_case_id_field,
        )
    except RowIdentityError as error:
        outcome = _failed(spec.evaluation_name, str(error), None)
        if spec.required:
            raise PublicationFailedError(outcome) from error
        logger.warning("Publication to Intake failed for evaluation %r: %s", spec.evaluation_name, error)
        return outcome

    return publish_agent_eval_result(adapted, spec=spec, target=target, workspace=workspace, intake=intake)


def tagging_run_id(ctx: JobContext) -> str:
    """Return the run id of a run whose agent tags its traces, the same for every attempt of a job.

    The eval session ids the agent tags its traces with derive from it. Its secret means only this run can name them;
    the job id alone is visible to anyone who can see the job. It is kept in persistent storage, which every attempt
    of a job shares, so a rerun tags and publishes under the same sessions instead of adding new ones. It is written
    by rename, and an empty file, which a crash can still leave behind, counts as none. A local run has no attempts,
    so nothing is stored and each run gets an id of its own.
    """
    secret = secrets.token_hex(16)
    if ctx.job_id is None:
        return f"local.{secret}"
    path = ctx.storage.persistent / TAGGING_RUN_ID_FILE_NAME
    if path.exists() and (stored := path.read_text(encoding="utf-8")):
        return stored
    run_id = f"{ctx.job_id}.{secret}"
    staged = path.with_name(f"{path.name}.tmp")
    staged.write_text(run_id, encoding="utf-8")
    staged.replace(path)
    return run_id


def eval_session_headers(
    *, run_id: str, evaluation_name: str, workspace: str, task_id: str, trial_id: str
) -> dict[str, str]:
    """Request headers that tell the agent which eval session one trial is published under.

    A Fabric agent that exports to this workspace's Intake tags its trace with them, so Intake can show the trial on
    the agent's own trace.
    """
    return {
        name: encode_eval_header(value)
        for name, value in (
            (EVAL_SESSION_HEADER, session_id_for(run_id, trial_id)),
            (EVALUATION_HEADER, evaluation_name),
            (EVAL_TEST_CASE_HEADER, task_id),
            (EVAL_WORKSPACE_HEADER, workspace),
        )
    }


class EvalRowHeaders:
    """The :func:`eval_session_headers` of each dataset row. The SDK calls this once with every row as evaluated."""

    def __init__(self, *, run_id: str, spec: RowIntakePublicationSpec, workspace: str) -> None:
        self.run_id = run_id
        self.spec = spec
        self.workspace = workspace

    def __call__(self, items: Sequence[Mapping[str, Any]]) -> list[dict[str, str]] | None:
        """Return one header mapping per row, or ``None`` when the rows have no unique ids to tag.

        Publishing needs those ids too, so when it is required the run fails here, before generation.
        """
        try:
            identities = trial_identities(items, self.spec.test_case_id_field)
        except RowIdentityError as error:
            if self.spec.required:
                raise PublicationFailedError(_failed(self.spec.evaluation_name, str(error), None)) from error
            logger.warning("Sending no eval headers for evaluation %r: %s", self.spec.evaluation_name, error)
            return None
        return [
            eval_session_headers(
                run_id=self.run_id,
                evaluation_name=self.spec.evaluation_name,
                workspace=self.workspace,
                task_id=task_id,
                trial_id=trial_id,
            )
            for task_id, trial_id in identities
        ]
