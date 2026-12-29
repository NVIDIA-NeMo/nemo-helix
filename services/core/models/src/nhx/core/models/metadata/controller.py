# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import asyncio
import logging
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from time import monotonic
from typing import Protocol

import httpx
from nemo_helix_plugin.client.client import AsyncNemoClient
from nemo_helix_plugin.client.errors import ConflictError, NemoClientError, NotFoundError, UnprocessableEntityError
from nemo_helix_plugin.client.types import PreparedRequest
from nemo_helix_plugin.discovery import discover_entry_points
from nemo_helix_plugin.models.backends import GenericHTTPBackendConfig
from nemo_helix_plugin.models.client import AsyncModelsClient
from nemo_helix_plugin.models.metadata import (
    METADATA_SOURCES_GROUP,
    MetadataSourceContext,
    MetadataTarget,
    NemoModelMetadataSource,
    SourceDeclinedError,
    SourceUnavailableError,
)
from nemo_helix_plugin.models.refs import ModelEntityRefLike, parse_workspace_name_ref, served_model_name_for_entity
from nemo_helix_plugin.models.types import (
    ModelEntity,
    ModelMetadata,
    ModelProvider,
    UpdateModelMetadataRequest,
)
from nemo_helix_plugin.secrets.client import AsyncSecretsClient
from nhx.core.models.config import MetadataControllerConfig
from nhx.core.models.constants import MODEL_METADATA_TARGET_NOT_FOUND
from nhx.core.models.entities import Model
from nhx.core.models.metadata.provider_source import ProviderModelsSource
from nhx.core.models.metadata.reasoning_table import REASONING_TABLE_SOURCE, with_family_reasoning
from pydantic import BaseModel

logger = logging.getLogger(__name__)

_PAGE_SIZE = 100
_ACCEPT_ENCODING = "gzip, deflate"


def build_http_client(config: MetadataControllerConfig) -> httpx.AsyncClient:
    # httpx 0.28 fails to decode NGC's zstd responses ("cannot use a decompressobj multiple times").
    return httpx.AsyncClient(timeout=config.request_timeout_seconds, headers={"Accept-Encoding": _ACCEPT_ENCODING})


def load_plugin_sources() -> list[NemoModelMetadataSource]:
    sources: list[NemoModelMetadataSource] = []
    for name, entry_point in sorted(discover_entry_points(METADATA_SOURCES_GROUP).items()):
        try:
            source_cls = entry_point.load()
            sources.append(source_cls())
        except Exception:
            logger.exception("Failed to load model metadata source %s", name)
    return sources


def upstream_model_id(model: ModelEntityRefLike, provider: ModelProvider, *, endpoint_model_id: str | None) -> str:
    return served_model_name_for_entity(provider, model) or endpoint_model_id or model.name


class _MetadataEndpoint(Protocol):
    @property
    def model_id(self) -> str | None: ...


class MetadataLookupModel(ModelEntityRefLike, Protocol):
    @property
    def id(self) -> str: ...

    @property
    def model_providers(self) -> Sequence[str]: ...

    @property
    def metadata(self) -> ModelMetadata | None: ...

    @property
    def api_endpoint(self) -> _MetadataEndpoint | None: ...


@dataclass(frozen=True)
class LookupResult:
    metadata: ModelMetadata | None
    failure: str | None = None


class MetadataLookupResponse(BaseModel):
    metadata: ModelMetadata | None
    provider_failed: bool


def _metadata_target_missing(exc: NotFoundError) -> bool:
    return isinstance(exc.body, dict) and exc.body.get("code") == MODEL_METADATA_TARGET_NOT_FOUND


class ModelMetadataController:
    """Keeps ``ModelEntity.metadata`` filled in from the source that handles each model's provider."""

    def __init__(
        self,
        config: MetadataControllerConfig,
        client: AsyncNemoClient,
        http: httpx.AsyncClient,
        plugin_sources: list[NemoModelMetadataSource],
    ) -> None:
        self._config = config
        self._models_client = AsyncModelsClient.from_client(client)
        self._secrets_client = AsyncSecretsClient.from_client(client)
        self._ctx = MetadataSourceContext(http=http, api_key_resolver=self._provider_api_key)
        self._plugin_sources = plugin_sources
        self._provider_source = ProviderModelsSource(client, request_timeout_seconds=config.request_timeout_seconds)
        self._providers: dict[str, ModelProvider] = {}
        self._registered_lookup_lock = asyncio.Lock()
        self._registered_cache_expires_at = 0.0
        self._retry_after: dict[str, float] = {}
        self._consecutive_failures: dict[str, int] = {}

    @property
    def source_names(self) -> list[str]:
        return [*(source.name for source in self._plugin_sources), self._provider_source.name]

    def sources_for(self, provider: ModelProvider) -> list[NemoModelMetadataSource]:
        handling: list[NemoModelMetadataSource] = []
        for source in self._plugin_sources:
            try:
                if source.handles(provider):
                    handling.append(source)
            except Exception:
                logger.exception("Metadata source %s failed to check provider %s", source.name, provider.name)
        handling.sort(key=lambda source: source.detects_at_fetch)
        return [*handling, self._provider_source]

    async def _ask_sources(self, target: MetadataTarget) -> tuple[str, ModelMetadata | None]:
        for source in self.sources_for(target.provider):
            try:
                return source.name, await source.fetch(target, self._ctx)
            except SourceDeclinedError:
                continue
            except Exception as exc:
                raise SourceUnavailableError(f"{source.name} failed for {target.upstream_model_id}: {exc}") from exc
        return self._provider_source.name, None

    async def reconcile(self, on_progress: Callable[[], None] | None = None) -> None:
        for model in await self.list_models_to_refresh():
            try:
                snapshot = await self._get_model_snapshot(model)
                await self.reconcile_model(snapshot)
            except NotFoundError as exc:
                if _metadata_target_missing(exc):
                    logger.debug("Model was deleted before metadata refresh: %s/%s", model.workspace, model.name)
                else:
                    logger.warning(
                        "Models API metadata endpoint unavailable for %s/%s; will retry metadata refresh",
                        model.workspace,
                        model.name,
                    )
            except Exception:
                logger.exception("Failed to refresh metadata for model %s/%s", model.workspace, model.name)
            if on_progress is not None:
                on_progress()

    async def list_models_to_refresh(self) -> list[ModelEntity]:
        try:
            self._providers = await self._list_providers()
            models = await self._list_models()
        except NemoClientError:
            logger.exception("Failed to list models or providers")
            return []
        for source in [*self._plugin_sources, self._provider_source]:
            source.begin_cycle()
        now = datetime.now(timezone.utc)
        return [model for model in models if self.needs_refresh(model, now)]

    def needs_refresh(self, model: ModelEntity, now: datetime) -> bool:
        if not model.model_providers:
            return False
        metadata = model.metadata
        refresh_interval = timedelta(seconds=self._config.refresh_interval_seconds)
        if (
            metadata is not None
            and metadata.refreshed_at is not None
            and now - metadata.refreshed_at < refresh_interval
        ):
            return False
        retry_after = self._retry_after.get(f"{model.workspace}/{model.name}")
        if retry_after is not None and monotonic() < retry_after:
            return False
        return True

    async def _get_model_snapshot(self, model: ModelEntity) -> Model:
        response = await self._models_client.send(
            PreparedRequest(
                path_template="/apis/models/v2/workspaces/{workspace}/models/{model_id}/metadata",
                path_params={"workspace": model.workspace, "model_id": model.id},
                method="GET",
                content=None,
                content_type=None,
                response_type=Model,
            )
        )
        return response.data()

    async def reconcile_model(self, model: Model) -> None:
        model_key = f"{model.workspace}/{model.name}"
        result = await self.look_up(model, refreshed_at=datetime.now(timezone.utc))
        if result.failure is not None:
            delay = self._record_failure(model_key)
            logger.warning(
                "Skipped metadata refresh for model %s (%s); retrying in %.0fs", model_key, result.failure, delay
            )
            return
        self._consecutive_failures.pop(model_key, None)
        if result.metadata is None:
            self._retry_after[model_key] = monotonic() + self._config.refresh_interval_seconds
            logger.debug("No metadata found for model %s", model_key)
            return
        self._retry_after.pop(model_key, None)
        try:
            await self._models_client.update_model_metadata(
                workspace=model.workspace,
                model_id=model.id,
                body=UpdateModelMetadataRequest(metadata=result.metadata, expected_db_version=model.db_version),
            )
        except ConflictError as exc:
            logger.debug("Skipped metadata update for model %s: %s", model_key, exc)
            return
        except NotFoundError as exc:
            if _metadata_target_missing(exc):
                logger.debug("Model was deleted before metadata update: %s", model_key)
            else:
                logger.warning(
                    "Models API conditional write unavailable for %s; will retry metadata refresh", model_key
                )
            return
        logger.info("Updated metadata for model %s from %s", model_key, result.metadata.sources)

    async def _provider_api_key(self, provider: ModelProvider) -> str | None:
        connection = provider.connection_config
        secret_name = connection.api_key_secret_name if isinstance(connection, GenericHTTPBackendConfig) else None
        if not secret_name:
            return None
        try:
            secret = (await self._secrets_client.access_secret(workspace=provider.workspace, name=secret_name)).data()
        except NemoClientError as exc:
            raise SourceUnavailableError(
                f"Could not read the API key for provider {provider.workspace}/{provider.name}: {exc}"
            ) from exc
        return secret.value

    def _record_failure(self, model_key: str) -> float:
        failures = self._consecutive_failures.get(model_key, 0) + 1
        self._consecutive_failures[model_key] = failures
        delay = min(self._config.interval_seconds * (2 ** (failures - 1) - 1), self._config.refresh_interval_seconds)
        self._retry_after[model_key] = monotonic() + delay
        return delay

    async def look_up(self, model: MetadataLookupModel, refreshed_at: datetime) -> LookupResult:
        failure: str | None = None
        fallback_model_id: str | None = None
        endpoint_model_id = model.api_endpoint.model_id if model.api_endpoint is not None else None
        for provider_ref in model.model_providers:
            provider = self._providers.get(provider_ref)
            if provider is None:
                continue
            target = MetadataTarget(
                upstream_model_id=upstream_model_id(model, provider, endpoint_model_id=endpoint_model_id),
                provider=provider,
            )
            try:
                source_name, metadata = await self._ask_sources(target)
            except SourceUnavailableError as exc:
                failure = str(exc)
                continue
            if metadata is not None and metadata != ModelMetadata():
                stamped = metadata.model_copy(update={"sources": [source_name], "refreshed_at": refreshed_at})
                return LookupResult(metadata=with_family_reasoning(stamped, target.upstream_model_id))
            fallback_model_id = target.upstream_model_id
        if failure is None and fallback_model_id is not None and not _has_source_metadata(model.metadata):
            without_table = _without_table_reasoning(model.metadata)
            table_only = with_family_reasoning(without_table, fallback_model_id)
            dropped_table_reasoning = without_table is not model.metadata
            if table_only is not None and (table_only.reasoning is not None or dropped_table_reasoning):
                return LookupResult(metadata=table_only.model_copy(update={"refreshed_at": refreshed_at}))
        return LookupResult(metadata=None, failure=failure)

    async def lookup_registered_model(self, model: ModelEntity) -> LookupResult:
        """Resolve credentials only for providers linked to the stored model."""
        async with self._registered_lookup_lock:
            now = monotonic()
            if now >= self._registered_cache_expires_at:
                for source in [*self._plugin_sources, self._provider_source]:
                    source.begin_cycle()
                self._registered_cache_expires_at = now + self._config.interval_seconds

            self._providers = {}
            for reference in model.model_providers:
                try:
                    workspace, name = parse_workspace_name_ref(reference, label="Provider reference")
                except ValueError:
                    continue
                try:
                    response = await self._models_client.get_provider(workspace=workspace, name=name)
                    self._providers[reference] = response.data()
                except (NotFoundError, UnprocessableEntityError):
                    continue
            return await self.look_up(model, datetime.now(timezone.utc))

    async def _list_providers(self) -> dict[str, ModelProvider]:
        page = await self._models_client.list_providers(workspace="-", query_params={"page_size": _PAGE_SIZE})
        return {f"{provider.workspace}/{provider.name}": provider async for provider in page.items()}

    async def _list_models(self) -> list[ModelEntity]:
        page = await self._models_client.list_models(
            workspace="-", query_params={"page_size": _PAGE_SIZE, "verbose": False}
        )
        return [model async for model in page.items()]


def _without_table_reasoning(metadata: ModelMetadata | None) -> ModelMetadata | None:
    if metadata is None or REASONING_TABLE_SOURCE not in metadata.sources:
        return metadata
    return metadata.model_copy(update={"reasoning": None, "sources": []})


def _has_source_metadata(metadata: ModelMetadata | None) -> bool:
    return metadata is not None and any(source != REASONING_TABLE_SOURCE for source in metadata.sources)
