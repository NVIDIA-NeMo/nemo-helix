# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Compass plugin HTTP service.

Mounts Insight CRUD routes under ``/apis/compass/v2/workspaces/{workspace}/``.
Discovered by the platform via the ``nemo.services`` entry-point.
"""

import asyncio
import logging
import re
from typing import ClassVar

from fastapi import APIRouter, Depends, HTTPException, Query
from nemo_compass_plugin._perms import AnalysisConfigPerms, AnalysisRunStatusPerms, InsightPerms
from nemo_compass_plugin.analyst import CompassAnalyst
from nemo_compass_plugin.authz import scope
from nemo_compass_plugin.entities import (
    AnalysisConfig,
    AnalysisRunStatus,
    Insight,
    InsightStatus,
)
from nemo_compass_plugin.schema import (
    AnalysisConfigPage,
    AnalysisRunStatusPage,
    CreateInsightRequest,
    EnableAnalysisConfigRequest,
    InsightListItem,
    InsightPage,
    UpdateAnalysisConfigRequest,
    UpdateAnalysisRunStatusRequest,
    UpdateInsightRequest,
)
from nemo_helix_plugin.agents.client import AsyncAgentsClient
from nemo_helix_plugin.agents.types import PluginManagedAgentSpec, RegisterAgentRequest
from nemo_helix_plugin.api.pagination import PageParams, make_page_dep
from nemo_helix_plugin.api.workspace_errors import raise_for_workspace_not_found
from nemo_helix_plugin.authz import CallerKind, path_rule
from nemo_helix_plugin.client.client import AsyncNemoClient
from nemo_helix_plugin.client.errors import (
    ConflictError,
    NemoHTTPError,
    NemoResponseValidationError,
    NemoTransportError,
)
from nemo_helix_plugin.dependencies import get_nemo_client
from nemo_helix_plugin.entities import (
    EntityValidationError as NemoEntityValidationError,
)
from nemo_helix_plugin.entity_client import (
    NemoEntitiesClient,
    NemoEntityConflictError,
    NemoEntityNotFoundError,
    get_entity_client,
)
from nemo_helix_plugin.entity_naming import NAME_PATTERN
from nemo_helix_plugin.intake.client import AsyncIntakeClient
from nemo_helix_plugin.log_utils import sanitize_for_log
from nemo_helix_plugin.schema import PaginationData
from nemo_helix_plugin.service import NemoService, RouterSpec
from nhx.intake.spans.api.dependencies import SpansServiceDep

logger = logging.getLogger(__name__)


def _to_list_item(insight: Insight) -> InsightListItem:
    item = InsightListItem.model_validate(insight.model_dump(exclude_computed_fields=True))
    if insight.__pydantic_private__ is not None:
        item.__pydantic_private__ = insight.__pydantic_private__.copy()
    return item


# Upper bound on in-flight Intake requests while counting Experiments for one page of insights.
_MAX_CONCURRENT_COUNT_REQUESTS = 8


async def _count_experiments_by_insight(
    client: AsyncNemoClient, *, workspace: str, insight_ids: list[str]
) -> dict[str, int]:
    """Count live Intake Experiments per insight, using the caller's credentials.

    Makes one ``page_size=1``, ``include_evaluation_count=False`` ``list_experiments`` request per insight
    (Intake's ``insight_id`` filter takes one value) and reads ``total_results``. At most
    ``_MAX_CONCURRENT_COUNT_REQUESTS`` run at once, and the rest are cancelled on the first failure. Raises
    on any failure, so callers get all counts or none. Needs the caller's Intake read access.
    """
    intake = AsyncIntakeClient.from_client(client)
    semaphore = asyncio.Semaphore(_MAX_CONCURRENT_COUNT_REQUESTS)

    async def count(insight_id: str) -> tuple[str, int]:
        async with semaphore:
            response = await intake.list_experiments(
                workspace=workspace,
                query_params={"page_size": 1, "include_evaluation_count": False, "filter": {"insight_id": insight_id}},
            )
        return insight_id, int(response.page().metadata["total_results"])

    tasks = [asyncio.create_task(count(insight_id)) for insight_id in insight_ids]
    try:
        return dict(await asyncio.gather(*tasks))
    except BaseException:
        # gather() re-raises the first failure but leaves its siblings running; stop them.
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        raise


async def _fill_experiment_counts(client: AsyncNemoClient, *, workspace: str, items: list[InsightListItem]) -> None:
    """Set ``experiment_count`` on each item, or leave every count unset if Intake cannot count."""
    try:
        counts = await _count_experiments_by_insight(
            client, workspace=workspace, insight_ids=[item.id for item in items]
        )
    except NemoHTTPError as exc:
        if exc.status_code == 403:
            # Expected for callers without Intake read access: not an error, just no counts.
            logger.info(
                "Caller cannot read Intake experiments in workspace '%s'; leaving insight counts unset",
                sanitize_for_log(workspace),
            )
        else:
            logger.exception("Failed to count experiments for insights")
    except Exception:
        logger.exception("Failed to count experiments for insights")
    else:
        for item in items:
            item.experiment_count = counts.get(item.id, 0)
            # Same value under the pre-rename name, for older clients.
            item.experiment_group_count = item.experiment_count


class CompassService(NemoService):
    """NeMo Compass plugin service.

    Exposes CRUD routes for :class:`~nemo_compass_plugin.entities.Insight` —
    Compass agent's primary output. Routes are mounted under
    ``/apis/compass/v2/workspaces/{workspace}/``.
    """

    name: ClassVar[str] = "compass"
    permission_namespace: ClassVar[str] = "insights"
    dependencies: ClassVar[list[str]] = ["entities", "jobs", "intake", "models", "agents"]

    def get_routers(self) -> list[RouterSpec]:
        return [
            RouterSpec(
                _build_insights_router(),
                tag="Compass Insights",
                description="CRUD for Compass-authored Insight entities.",
                prefix="/v2/workspaces/{workspace}",
            ),
            RouterSpec(
                _build_analysis_configs_router(),
                tag="Compass Analysis Configs",
                description="Per-agent opt-in state for periodic insights analysis.",
                prefix="/v2/workspaces/{workspace}",
            ),
            RouterSpec(
                _build_analysis_run_statuses_router(),
                tag="Compass Analysis Run Statuses",
                description="Machine-written state for periodic insights analysis.",
                prefix="/v2/workspaces/{workspace}",
            ),
        ]


# The jobs backing AnalysisRuns read and write Insights through a task client,
# which calls as ``service:compass`` on behalf of the run's submitter.
# A principal-only rule would deny those calls whenever authz is enforced.
# Delete stays principal-only: the job never removes an Insight.
_COMPASS_CALLERS = [CallerKind.PRINCIPAL, CallerKind.SERVICE_PRINCIPAL]


async def _apply_resolution(
    client: AsyncNemoClient, insight: Insight, body: CreateInsightRequest | UpdateInsightRequest
) -> None:
    status = body.status or insight.status
    if status != InsightStatus.RESOLVED:
        if body.resolved_by_evaluation is not None or body.resolution_note is not None:
            raise HTTPException(status_code=422, detail="Resolution metadata requires resolved status.")
        insight.resolved_by_evaluation = insight.resolved_by_evaluation_id = insight.resolution_note = None
        return

    if "resolved_by_evaluation" in body.model_fields_set:
        name = body.resolved_by_evaluation
        evaluation_id = None
        if name is not None:
            if not re.fullmatch(NAME_PATTERN, name):
                raise HTTPException(status_code=422, detail="Expected a workspace-local evaluation name.")
            # Use the request-scoped client: the caller must be allowed to read this evaluation.
            try:
                evaluation = (
                    await AsyncIntakeClient.from_client(client).get_evaluation(workspace=insight.workspace, name=name)
                ).data()
            except NemoHTTPError as exc:
                if exc.status_code == 403:
                    raise HTTPException(status_code=403, detail="You cannot read the resolving evaluation.") from exc
                if exc.status_code == 404:
                    raise HTTPException(
                        status_code=404, detail="Resolving evaluation not found in this workspace."
                    ) from exc
                logger.warning(
                    "Intake returned HTTP %s reading resolution evidence in workspace '%s'",
                    exc.status_code,
                    sanitize_for_log(insight.workspace),
                )
                raise HTTPException(status_code=502, detail="Intake could not read the resolving evaluation.") from exc
            except NemoTransportError as exc:
                logger.warning(
                    "Intake request for resolution evidence failed in workspace '%s'",
                    sanitize_for_log(insight.workspace),
                )
                raise HTTPException(status_code=503, detail="Intake is unavailable.") from exc
            except NemoResponseValidationError as exc:
                logger.warning(
                    "Intake returned invalid resolution evidence in workspace '%s'",
                    sanitize_for_log(insight.workspace),
                )
                raise HTTPException(status_code=502, detail="Intake returned an invalid evaluation response.") from exc
            if evaluation.workspace != insight.workspace or evaluation.name != name:
                raise HTTPException(status_code=404, detail="Resolving evaluation not found in this workspace.")
            evaluation_id = evaluation.id
        insight.resolved_by_evaluation = name
        insight.resolved_by_evaluation_id = evaluation_id
    if "resolution_note" in body.model_fields_set:
        insight.resolution_note = body.resolution_note


def _build_insights_router() -> APIRouter:
    router = APIRouter()

    @router.post(
        "/insights",
        response_model=Insight,
        status_code=201,
        tags=["Compass Insights"],
    )
    @scope.write
    @path_rule(callers=_COMPASS_CALLERS, permissions=[InsightPerms.CREATE])
    async def create_insight(
        workspace: str,
        body: CreateInsightRequest,
        client: AsyncNemoClient = Depends(get_nemo_client),
        entity_client: NemoEntitiesClient = Depends(get_entity_client),
    ) -> Insight:
        """Create a new Insight. The store auto-generates the slug name."""
        insight = Insight(
            workspace=workspace,
            compass_id=body.compass_id,
            title=body.title,
            agent=body.agent,
            description=body.description,
            status=body.status,
            evidence=list(body.evidence),
            updated_date=body.updated_date,
            severity=body.severity,
            confidence=body.confidence,
        )
        await _apply_resolution(client, insight, body)
        try:
            saved = await entity_client.create(insight)
        except NemoEntityValidationError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        except Exception as exc:
            logger.exception("Failed to create insight")
            raise HTTPException(status_code=500, detail="Failed to create insight.") from exc
        return saved

    @router.get(
        "/insights",
        response_model=InsightPage,
        tags=["Compass Insights"],
    )
    @scope.read
    @path_rule(callers=_COMPASS_CALLERS, permissions=[InsightPerms.LIST])
    async def list_insights(
        workspace: str,
        spans_service: SpansServiceDep,
        page_params: PageParams = Depends(make_page_dep(default_size=20, max_size=100)),
        sort: str = Query(
            default="-created_at",
            description="Sort field. Prefix with '-' for descending (e.g. '-created_at').",
        ),
        agent: str | None = Query(default=None, description="Filter by agent name."),
        status: InsightStatus | None = Query(default=None, description="Filter by lifecycle status."),
        include_experiment_count: bool = Query(
            default=True,
            description=(
                "Whether to fill in each insight's `experiment_count`. Counting makes one Intake request "
                "per insight, so pass false when the counts are not needed. When false, the count is null."
            ),
        ),
        client: AsyncNemoClient = Depends(get_nemo_client),
        entity_client: NemoEntitiesClient = Depends(get_entity_client),
    ) -> InsightPage:
        """List Insights with pagination, sort, and basic filters."""
        filter_obj: dict[str, object] = {}
        if agent is not None:
            filter_obj["agent"] = agent
        if status is not None:
            filter_obj["status"] = status.value

        try:
            result = await entity_client.list(
                Insight,
                workspace=workspace,
                page=page_params.page,
                page_size=page_params.page_size,
                sort=sort,
                filter_obj=filter_obj or None,
            )
        except Exception as exc:
            raise_for_workspace_not_found(exc, workspace)
            logger.exception("Failed to list insights")
            raise HTTPException(status_code=500, detail="Failed to list insights.") from exc

        items = [_to_list_item(insight) for insight in result.data]
        if items:
            if include_experiment_count:
                await _fill_experiment_counts(client, workspace=workspace, items=items)

            try:
                last_seen_at = await spans_service.latest_trace_started_at_by_group(
                    workspace=workspace,
                    trace_refs_by_group={item.id: [entry.trace_id for entry in item.evidence] for item in items},
                )
            except Exception:
                logger.exception("Failed to find latest traces for insights")
            else:
                for item in items:
                    item.last_seen_at = last_seen_at.get(item.id)

        pagination = PaginationData.model_validate(result.pagination.model_dump()) if result.pagination else None
        return InsightPage(
            data=items,
            pagination=pagination,
            sort=sort,
            filter=filter_obj or None,
        )

    @router.get(
        "/insights/{insight_id}",
        response_model=Insight,
        tags=["Compass Insights"],
    )
    @scope.read
    @path_rule(callers=_COMPASS_CALLERS, permissions=[InsightPerms.READ])
    async def get_insight(
        workspace: str,
        insight_id: str,
        entity_client: NemoEntitiesClient = Depends(get_entity_client),
    ) -> Insight:
        """Get a single Insight by its store-assigned id."""
        return await _get_insight(entity_client, workspace=workspace, insight_id=insight_id)

    @router.patch(
        "/insights/{insight_id}",
        response_model=Insight,
        tags=["Compass Insights"],
    )
    @scope.write
    @path_rule(callers=_COMPASS_CALLERS, permissions=[InsightPerms.UPDATE])
    async def update_insight(
        workspace: str,
        insight_id: str,
        body: UpdateInsightRequest,
        client: AsyncNemoClient = Depends(get_nemo_client),
        entity_client: NemoEntitiesClient = Depends(get_entity_client),
    ) -> Insight:
        """Partially update an Insight by id. Omitted fields are unchanged."""
        insight = await _get_insight(entity_client, workspace=workspace, insight_id=insight_id)

        await _apply_resolution(client, insight, body)
        if body.title is not None:
            insight.title = body.title
        if body.agent is not None:
            insight.agent = body.agent
        if body.description is not None:
            insight.description = body.description
        if body.status is not None:
            insight.status = body.status
        if "severity" in body.model_fields_set:
            insight.severity = body.severity
        if "confidence" in body.model_fields_set:
            insight.confidence = body.confidence
        if body.updated_date is not None:
            insight.updated_date = body.updated_date
        if body.evidence is not None:
            insight.evidence = list(body.evidence)

        try:
            saved = await entity_client.update(insight)
        except NemoEntityNotFoundError as exc:
            raise _insight_not_found(insight_id, workspace) from exc
        except NemoEntityValidationError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        except Exception as exc:
            logger.exception("Failed to update insight")
            raise HTTPException(status_code=500, detail="Failed to update insight.") from exc
        return saved

    @router.delete(
        "/insights/{insight_id}",
        status_code=204,
        tags=["Compass Insights"],
    )
    @scope.write
    @path_rule(callers=[CallerKind.PRINCIPAL], permissions=[InsightPerms.DELETE])
    async def delete_insight(
        workspace: str,
        insight_id: str,
        entity_client: NemoEntitiesClient = Depends(get_entity_client),
    ) -> None:
        """Delete an Insight by its store-assigned id. Returns 204 on success."""
        insight = await _get_insight(entity_client, workspace=workspace, insight_id=insight_id)
        try:
            await entity_client.delete_by_id(Insight, insight.id, expected_db_version=insight.db_version)
        except NemoEntityNotFoundError as exc:
            raise _insight_not_found(insight_id, workspace) from exc
        except NemoEntityConflictError as exc:
            raise HTTPException(status_code=409, detail="Concurrent modification - please retry.") from exc
        except Exception as exc:
            logger.exception("Failed to delete insight")
            raise HTTPException(status_code=500, detail="Failed to delete insight.") from exc

    return router


def _insight_not_found(insight_id: str, workspace: str) -> HTTPException:
    """Standard 404 for an Insight that is missing or in another workspace."""
    return HTTPException(
        status_code=404,
        detail=f"Insight '{insight_id}' not found in workspace '{workspace}'.",
    )


async def _get_insight(entity_client: NemoEntitiesClient, *, workspace: str, insight_id: str) -> Insight:
    """Load an Insight by id within ``workspace``.

    The lookup is scoped to the path's workspace, which authorization checks against,
    so an Insight in another workspace is reported as not found.
    """
    try:
        return await entity_client.find_one(Insight, workspace=workspace, filter_obj={"id": insight_id})
    except NemoEntityNotFoundError as exc:
        raise _insight_not_found(insight_id, workspace) from exc
    except Exception as exc:
        logger.exception("Failed to get insight")
        raise HTTPException(status_code=500, detail="Failed to get insight.") from exc


def _config_not_found(agent: str, workspace: str) -> str:
    """Standard 404 detail for a missing analysis config."""
    return f"Analysis config for agent '{agent}' not found in workspace '{workspace}'."


def _run_status_not_found(agent: str, workspace: str) -> str:
    """Standard 404 detail for a missing analysis run status."""
    return f"Analysis run status for agent '{agent}' not found in workspace '{workspace}'."


async def _get_or_create_analysis_config(
    entity_client: NemoEntitiesClient,
    *,
    workspace: str,
    agent: str,
    enabled_if_created: bool,
    default_model: str = "",
    fast_model: str = "",
) -> tuple[AnalysisConfig, bool]:
    """Fetch an analysis config, creating a default one if it is absent.

    Returns the config and whether it was freshly created. Raises
    :class:`HTTPException` (500) on unexpected fetch failures.
    """
    try:
        config = await entity_client.get(AnalysisConfig, name=agent, workspace=workspace)
        return config, False
    except NemoEntityNotFoundError:
        pass
    except Exception as exc:
        logger.exception("Failed to fetch analysis config")
        raise HTTPException(status_code=500, detail="Failed to fetch analysis config.") from exc

    config = AnalysisConfig(
        name=agent,
        workspace=workspace,
        agent=agent,
        enabled=enabled_if_created,
        default_model=default_model,
        fast_model=fast_model,
    )
    try:
        return await entity_client.create(config), True
    except NemoEntityConflictError:
        existing = await entity_client.get(AnalysisConfig, name=agent, workspace=workspace)
        return existing, False


async def _get_or_create_analysis_run_status(
    entity_client: NemoEntitiesClient,
    *,
    workspace: str,
    agent: str,
) -> AnalysisRunStatus:
    """Fetch an analysis run status, creating a default one if it is absent."""
    try:
        return await entity_client.get(AnalysisRunStatus, name=agent, workspace=workspace)
    except NemoEntityNotFoundError:
        pass
    except Exception as exc:
        logger.exception("Failed to fetch analysis run status")
        raise HTTPException(status_code=500, detail="Failed to fetch analysis run status.") from exc

    status = AnalysisRunStatus(name=agent, workspace=workspace, agent=agent)
    try:
        return await entity_client.create(status)
    except NemoEntityConflictError:
        return await entity_client.get(AnalysisRunStatus, name=agent, workspace=workspace)


async def _ensure_compass_agent(client: AsyncNemoClient, *, workspace: str) -> None:
    """Create the workspace's Compass agent, as the caller, unless it has one.

    Saving an analysis config is how a workspace starts using Compass, so the
    CLI and Studio share this one path to the agent its runs need. Best effort:
    a caller who may configure analysis but not create agents still gets the
    config saved, and the scheduler reports the missing agent on the config's
    run status.
    """
    try:
        if await CompassAnalyst.find_agent(workspace=workspace, client=client) is not None:
            return
        await AsyncAgentsClient.from_client(client).register_agent(
            workspace=workspace,
            body=RegisterAgentRequest(
                name=CompassAnalyst.default_name,
                plugin_managed_agent=PluginManagedAgentSpec(type=CompassAnalyst.type_id),
            ),
        )
    except ConflictError:
        # Created concurrently, or the name is taken by another agent; in the
        # latter case the scheduler reports the missing Compass agent.
        logger.info("Compass agent not created in workspace '%s': conflict", sanitize_for_log(workspace))
    except (NemoHTTPError, NemoTransportError) as exc:
        logger.warning(
            "Could not create the Compass agent in workspace '%s': %s",
            sanitize_for_log(workspace),
            sanitize_for_log(exc),
        )


def _build_analysis_configs_router() -> APIRouter:
    router = APIRouter()

    @router.post(
        "/analysis-configs/{agent}/enable",
        response_model=AnalysisConfig,
        tags=["Compass Analysis Configs"],
    )
    @scope.write
    @path_rule(callers=[CallerKind.PRINCIPAL], permissions=[AnalysisConfigPerms.ENABLE])
    async def enable_analysis_config(
        workspace: str,
        agent: str,
        body: EnableAnalysisConfigRequest,
        entity_client: NemoEntitiesClient = Depends(get_entity_client),
        client: AsyncNemoClient = Depends(get_nemo_client),
    ) -> AnalysisConfig:
        """Enable periodic insights analysis for one agent.

        Also creates the workspace's Compass agent (`compass.analyst`) if it has none.
        That is best effort: if the caller may not create agents, the config is still
        saved, and the scheduler reports the missing agent on the analysis status.
        """
        await _ensure_compass_agent(client, workspace=workspace)
        config, created = await _get_or_create_analysis_config(
            entity_client,
            workspace=workspace,
            agent=agent,
            enabled_if_created=True,
            default_model=body.default_model,
            fast_model=body.fast_model,
        )
        if created:
            return config

        config.enabled = True
        config.default_model = body.default_model
        config.fast_model = body.fast_model
        try:
            return await entity_client.update(config)
        except Exception as exc:
            logger.exception("Failed to enable analysis")
            raise HTTPException(status_code=500, detail="Failed to enable analysis config.") from exc

    @router.post(
        "/analysis-configs/{agent}/disable",
        response_model=AnalysisConfig,
        tags=["Compass Analysis Configs"],
    )
    @scope.write
    @path_rule(callers=[CallerKind.PRINCIPAL], permissions=[AnalysisConfigPerms.DISABLE])
    async def disable_analysis_config(
        workspace: str,
        agent: str,
        entity_client: NemoEntitiesClient = Depends(get_entity_client),
    ) -> AnalysisConfig:
        """Disable periodic insights analysis for one agent."""
        config, created = await _get_or_create_analysis_config(
            entity_client, workspace=workspace, agent=agent, enabled_if_created=False
        )
        if created:
            return config

        config.enabled = False
        try:
            return await entity_client.update(config)
        except Exception as exc:
            logger.exception("Failed to disable analysis")
            raise HTTPException(status_code=500, detail="Failed to disable analysis config.") from exc

    @router.get(
        "/analysis-configs",
        response_model=AnalysisConfigPage,
        tags=["Compass Analysis Configs"],
    )
    @scope.read
    @path_rule(callers=[CallerKind.PRINCIPAL], permissions=[AnalysisConfigPerms.LIST])
    async def list_analysis_configs(
        workspace: str,
        page_params: PageParams = Depends(make_page_dep(default_size=20, max_size=100)),
        sort: str = Query(default="-created_at", description="Sort field."),
        enabled: bool | None = Query(default=None, description="Filter by enabled state."),
        entity_client: NemoEntitiesClient = Depends(get_entity_client),
    ) -> AnalysisConfigPage:
        """List periodic analysis opt-in records."""
        filter_obj: dict[str, object] = {}
        if enabled is not None:
            filter_obj["enabled"] = enabled

        try:
            result = await entity_client.list(
                AnalysisConfig,
                workspace=workspace,
                page=page_params.page,
                page_size=page_params.page_size,
                sort=sort,
                filter_obj=filter_obj or None,
            )
        except Exception as exc:
            raise_for_workspace_not_found(exc, workspace)
            logger.exception("Failed to list analysis configs")
            raise HTTPException(status_code=500, detail="Failed to list analysis configs.") from exc

        pagination = PaginationData.model_validate(result.pagination.model_dump()) if result.pagination else None
        return AnalysisConfigPage(
            data=result.data,
            pagination=pagination,
            sort=sort,
            filter=filter_obj or None,
        )

    @router.get(
        "/analysis-configs/{agent}",
        response_model=AnalysisConfig,
        tags=["Compass Analysis Configs"],
    )
    @scope.read
    @path_rule(callers=[CallerKind.PRINCIPAL], permissions=[AnalysisConfigPerms.READ])
    async def get_analysis_config(
        workspace: str,
        agent: str,
        entity_client: NemoEntitiesClient = Depends(get_entity_client),
    ) -> AnalysisConfig:
        """Get periodic analysis opt-in state for one agent."""
        try:
            return await entity_client.get(AnalysisConfig, name=agent, workspace=workspace)
        except NemoEntityNotFoundError as exc:
            raise HTTPException(status_code=404, detail=_config_not_found(agent, workspace)) from exc
        except Exception as exc:
            logger.exception("Failed to get analysis config")
            raise HTTPException(status_code=500, detail="Failed to get analysis config.") from exc

    @router.patch(
        "/analysis-configs/{agent}",
        response_model=AnalysisConfig,
        tags=["Compass Analysis Configs"],
    )
    @scope.write
    @path_rule(callers=[CallerKind.PRINCIPAL], permissions=[AnalysisConfigPerms.UPDATE])
    async def update_analysis_config(
        workspace: str,
        agent: str,
        body: UpdateAnalysisConfigRequest,
        entity_client: NemoEntitiesClient = Depends(get_entity_client),
        client: AsyncNemoClient = Depends(get_nemo_client),
    ) -> AnalysisConfig:
        """Partially update periodic analysis state for one agent.

        Also creates the workspace's Compass agent (`compass.analyst`) if it has none.
        That is best effort: if the caller may not create agents, the config is still
        saved, and the scheduler reports the missing agent on the analysis status.
        """
        try:
            config = await entity_client.get(AnalysisConfig, name=agent, workspace=workspace)
        except NemoEntityNotFoundError as exc:
            raise HTTPException(status_code=404, detail=_config_not_found(agent, workspace)) from exc
        except Exception as exc:
            logger.exception("Failed to fetch analysis config")
            raise HTTPException(status_code=500, detail="Failed to fetch analysis config.") from exc

        for field, value in body.model_dump(exclude_unset=True).items():
            setattr(config, field, value)
        await _ensure_compass_agent(client, workspace=workspace)

        try:
            return await entity_client.update(config)
        except NemoEntityNotFoundError as exc:
            raise HTTPException(status_code=404, detail=_config_not_found(agent, workspace)) from exc
        except Exception as exc:
            logger.exception("Failed to update analysis config")
            raise HTTPException(status_code=500, detail="Failed to update analysis config.") from exc

    return router


def _build_analysis_run_statuses_router() -> APIRouter:
    router = APIRouter()

    @router.get(
        "/analysis-run-statuses",
        response_model=AnalysisRunStatusPage,
        tags=["Compass Analysis Run Statuses"],
    )
    @scope.read
    @path_rule(callers=[CallerKind.PRINCIPAL], permissions=[AnalysisRunStatusPerms.LIST])
    async def list_analysis_run_statuses(
        workspace: str,
        page_params: PageParams = Depends(make_page_dep(default_size=20, max_size=100)),
        sort: str = Query(default="-updated_at", description="Sort field."),
        entity_client: NemoEntitiesClient = Depends(get_entity_client),
    ) -> AnalysisRunStatusPage:
        """List machine-written periodic analysis run status records."""
        try:
            result = await entity_client.list(
                AnalysisRunStatus,
                workspace=workspace,
                page=page_params.page,
                page_size=page_params.page_size,
                sort=sort,
            )
        except Exception as exc:
            raise_for_workspace_not_found(exc, workspace)
            logger.exception("Failed to list analysis run statuses")
            raise HTTPException(status_code=500, detail="Failed to list analysis run statuses.") from exc

        pagination = PaginationData.model_validate(result.pagination.model_dump()) if result.pagination else None
        return AnalysisRunStatusPage(
            data=result.data,
            pagination=pagination,
            sort=sort,
            filter=None,
        )

    @router.get(
        "/analysis-run-statuses/{agent}",
        response_model=AnalysisRunStatus,
        tags=["Compass Analysis Run Statuses"],
    )
    @scope.read
    @path_rule(callers=[CallerKind.PRINCIPAL], permissions=[AnalysisRunStatusPerms.READ])
    async def get_analysis_run_status(
        workspace: str,
        agent: str,
        entity_client: NemoEntitiesClient = Depends(get_entity_client),
    ) -> AnalysisRunStatus:
        """Get machine-written periodic analysis run status for one agent."""
        try:
            return await entity_client.get(AnalysisRunStatus, name=agent, workspace=workspace)
        except NemoEntityNotFoundError as exc:
            raise HTTPException(status_code=404, detail=_run_status_not_found(agent, workspace)) from exc
        except Exception as exc:
            logger.exception("Failed to get analysis run status")
            raise HTTPException(status_code=500, detail="Failed to get analysis run status.") from exc

    @router.patch(
        "/analysis-run-statuses/{agent}",
        response_model=AnalysisRunStatus,
        tags=["Compass Analysis Run Statuses"],
    )
    @scope.write
    @path_rule(
        callers=[CallerKind.PRINCIPAL, CallerKind.SERVICE_PRINCIPAL],
        permissions=[AnalysisRunStatusPerms.UPDATE],
    )
    async def update_analysis_run_status(
        workspace: str,
        agent: str,
        body: UpdateAnalysisRunStatusRequest,
        entity_client: NemoEntitiesClient = Depends(get_entity_client),
    ) -> AnalysisRunStatus:
        """Create or partially update periodic analysis run status for one agent."""
        status = await _get_or_create_analysis_run_status(entity_client, workspace=workspace, agent=agent)
        for field, value in body.model_dump(exclude_unset=True).items():
            setattr(status, field, value)

        try:
            return await entity_client.update(status)
        except NemoEntityNotFoundError as exc:
            raise HTTPException(status_code=404, detail=_run_status_not_found(agent, workspace)) from exc
        except Exception as exc:
            logger.exception("Failed to update analysis run status")
            raise HTTPException(status_code=500, detail="Failed to update analysis run status.") from exc

    return router
