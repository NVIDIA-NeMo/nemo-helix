# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

from datetime import datetime, timedelta, timezone
from importlib.metadata import EntryPoint
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest
from nemo_helix_plugin.client.errors import ConflictError, InternalServerError
from nemo_helix_plugin.models.metadata import (
    MetadataSourceContext,
    MetadataTarget,
    NemoModelMetadataSource,
    SourceDeclinedError,
    SourceUnavailableError,
)
from nemo_helix_plugin.models.types import (
    APIEndpointData,
    ModelEntity,
    ModelMetadata,
    ModelProvider,
    ModelReasoning,
    ServedModelMapping,
)
from nhx.core.models.config import MetadataControllerConfig
from nhx.core.models.metadata import controller as controller_module
from nhx.core.models.metadata.controller import ModelMetadataController, build_http_client, upstream_model_id
from nhx.core.models.metadata.reasoning_table import REASONING_TABLE_SOURCE
from pydantic import ValidationError

NOW = datetime(2026, 11, 10, tzinfo=timezone.utc)
BUILD_HOST = "https://integrate.api.nvidia.com/v1"


class FakeSource(NemoModelMetadataSource):
    name = "fake"

    def __init__(self, result: ModelMetadata | None, host: str = BUILD_HOST) -> None:
        self.result = result
        self.host = host
        self.targets: list[MetadataTarget] = []

    def handles(self, provider: ModelProvider) -> bool:
        return provider.host_url == self.host

    async def fetch(self, target: MetadataTarget, ctx: MetadataSourceContext) -> ModelMetadata | None:
        self.targets.append(target)
        return self.result


class FailingSource(FakeSource):
    async def fetch(self, target: MetadataTarget, ctx: MetadataSourceContext) -> ModelMetadata | None:
        raise SourceUnavailableError("NGC returned HTTP 503")


class DecliningSource(FakeSource):
    name = "declining"
    detects_at_fetch = True

    def handles(self, provider: ModelProvider) -> bool:
        return True

    async def fetch(self, target: MetadataTarget, ctx: MetadataSourceContext) -> ModelMetadata | None:
        self.targets.append(target)
        raise SourceDeclinedError("not a LiteLLM proxy")


class AnsweringSource(FakeSource):
    name = "answering"
    detects_at_fetch = True

    def handles(self, provider: ModelProvider) -> bool:
        return True


class BrokenHandlesSource(FakeSource):
    def handles(self, provider: ModelProvider) -> bool:
        raise RuntimeError("bug")


def _model(metadata: ModelMetadata | None = None, providers: list[str] | None = None) -> ModelEntity:
    return ModelEntity(
        id="model-llama",
        created_at=NOW,
        updated_at=NOW,
        name="llama",
        workspace="default",
        model_providers=["default/nim"] if providers is None else providers,
        metadata=metadata,
    )


def _provider(name: str = "nim", host_url: str = BUILD_HOST) -> ModelProvider:
    return ModelProvider(
        created_at=NOW,
        updated_at=NOW,
        name=name,
        workspace="default",
        host_url=host_url,
        served_models=[
            ServedModelMapping(model_entity_id="default/llama", served_model_name="meta/llama-3.1-8b-instruct")
        ],
    )


def _controller(plugin_sources: list[NemoModelMetadataSource]) -> tuple[ModelMetadataController, MagicMock]:
    controller = ModelMetadataController(
        config=MetadataControllerConfig(), client=MagicMock(), http=MagicMock(), plugin_sources=plugin_sources
    )
    models_client = MagicMock()
    models_client.update_model = AsyncMock()
    controller._models_client = models_client
    controller._providers = {
        "default/nim": _provider(),
        "default/build": _provider("build"),
        "default/vllm": _provider("vllm", "http://vllm:8000/v1"),
    }
    return controller, models_client


def _written_metadata(models_client: MagicMock) -> ModelMetadata:
    return models_client.update_model.await_args.kwargs["body"].metadata


def test_upstream_model_id_uses_provider_served_model_name():
    assert upstream_model_id(_model(), _provider()) == "meta/llama-3.1-8b-instruct"


def test_upstream_model_id_falls_back_to_api_endpoint_then_name():
    unmapped = _provider().model_copy(update={"served_models": []})
    with_endpoint = _model().model_copy(
        update={"api_endpoint": APIEndpointData(url="http://x/v1", model_id="upstream-id")}
    )

    assert upstream_model_id(with_endpoint, unmapped) == "upstream-id"
    assert upstream_model_id(_model(), unmapped) == "llama"


def test_metadata_rejects_naive_refreshed_at():
    with pytest.raises(ValidationError):
        ModelMetadata(sources=["ngc"], refreshed_at=datetime(2026, 11, 10))


def test_sources_for_asks_the_plugin_that_handles_the_provider_first():
    plugin = FakeSource(None)
    controller, _ = _controller([plugin])

    assert [source.name for source in controller.sources_for(_provider())] == ["fake", "provider"]


def test_sources_for_asks_a_source_that_detects_at_fetch_after_the_others():
    controller, _ = _controller([DecliningSource(None), FakeSource(None)])

    assert [source.name for source in controller.sources_for(_provider())] == ["fake", "declining", "provider"]


async def test_look_up_asks_the_next_source_when_one_declines():
    declining = DecliningSource(None)
    answering = AnsweringSource(ModelMetadata(context_length=8192))
    controller, _ = _controller([declining, answering])

    result = await controller.look_up(_model(), refreshed_at=NOW)

    assert result.metadata is not None
    assert result.metadata.context_length == 8192
    assert result.metadata.sources == ["answering"]
    assert len(declining.targets) == 1


@pytest.mark.parametrize("plugins", [[], [FakeSource(None, host="https://other")], [BrokenHandlesSource(None)]])
def test_sources_for_falls_back_to_provider_models(plugins: list[NemoModelMetadataSource]):
    controller, _ = _controller(plugins)

    assert [source.name for source in controller.sources_for(_provider())] == ["provider"]


@pytest.mark.parametrize(
    ("model", "expected"),
    [
        (_model(), True),
        (_model(providers=[]), False),
        (_model(ModelMetadata(display_name="unsourced")), True),
        (_model(ModelMetadata(sources=["ngc"], refreshed_at=NOW - timedelta(hours=1))), False),
        (_model(ModelMetadata(sources=["ngc"], refreshed_at=NOW - timedelta(days=2))), True),
        (_model(ModelMetadata(sources=["ngc"])), True),
    ],
    ids=["no-metadata", "no-provider", "empty-sources", "fresh", "stale", "never-refreshed"],
)
def test_needs_refresh(model: ModelEntity, expected: bool):
    controller, _ = _controller([])

    assert controller.needs_refresh(model, NOW) is expected


async def test_reconcile_model_writes_metadata_from_the_provider_source():
    source = FakeSource(ModelMetadata(display_name="Llama 3.1 8B", context_length=131072))
    controller, models_client = _controller([source])

    await controller.reconcile_model(_model())

    assert source.targets == [MetadataTarget(upstream_model_id="meta/llama-3.1-8b-instruct", provider=_provider())]
    kwargs = models_client.update_model.await_args.kwargs
    assert (kwargs["workspace"], kwargs["name"]) == ("default", "llama")
    metadata = _written_metadata(models_client)
    assert metadata.display_name == "Llama 3.1 8B"
    assert metadata.sources == ["fake"]
    assert metadata.refreshed_at is not None


async def test_reconcile_model_skips_write_when_source_cannot_answer():
    stale = ModelMetadata(description="keep me", sources=["fake"], refreshed_at=NOW - timedelta(days=2))
    controller, models_client = _controller([FailingSource(None)])

    await controller.reconcile_model(_model(stale))

    models_client.update_model.assert_not_awaited()
    assert controller.needs_refresh(_model(), NOW) is True


async def test_reconcile_model_skips_retry_after_a_miss():
    controller, models_client = _controller([FakeSource(None)])

    await controller.reconcile_model(_model())

    assert controller.needs_refresh(_model(), NOW) is False
    models_client.update_model.assert_not_awaited()


async def test_reconcile_model_overwrites_metadata_with_empty_sources():
    controller, models_client = _controller([FakeSource(ModelMetadata(context_length=8192))])

    await controller.reconcile_model(_model(ModelMetadata(display_name="unsourced")))

    metadata = _written_metadata(models_client)
    assert metadata.context_length == 8192
    assert metadata.display_name is None
    assert metadata.sources == ["fake"]


async def test_reconcile_model_falls_through_to_next_provider():
    source = FakeSource(None)
    controller, models_client = _controller([source])
    controller._provider_source.fetch = AsyncMock(return_value=ModelMetadata(context_length=32768))

    await controller.reconcile_model(_model(providers=["default/nim", "default/vllm"]))

    metadata = _written_metadata(models_client)
    assert metadata.context_length == 32768
    assert metadata.sources == ["provider"]


async def test_reconcile_model_tolerates_conflict():
    controller, models_client = _controller([FakeSource(ModelMetadata(context_length=8192))])
    models_client.update_model.side_effect = ConflictError(httpx.Response(409, json={"detail": "conflict"}))

    await controller.reconcile_model(_model())

    models_client.update_model.assert_awaited_once()


async def test_reconcile_keeps_going_after_one_model_fails():
    controller, models_client = _controller([FakeSource(ModelMetadata(context_length=8192))])
    second = _model().model_copy(update={"name": "other"})
    models_client.update_model.side_effect = [InternalServerError(httpx.Response(500, json={})), None]
    controller.list_models_to_refresh = AsyncMock(return_value=[_model(), second])

    await controller.reconcile()

    assert models_client.update_model.await_count == 2


def test_load_plugin_sources_skips_sources_that_fail_to_load(monkeypatch: pytest.MonkeyPatch):
    good = MagicMock(spec=EntryPoint)
    good.load.return_value = lambda: FakeSource(None)
    broken = MagicMock(spec=EntryPoint)
    broken.load.side_effect = ImportError("missing dependency")
    monkeypatch.setattr(controller_module, "discover_entry_points", lambda group: {"ngc": good, "broken": broken})

    sources = controller_module.load_plugin_sources()

    assert [source.name for source in sources] == ["fake"]


async def test_http_client_does_not_request_zstd():
    async with build_http_client(MetadataControllerConfig()) as http:
        assert "zstd" not in http.headers["Accept-Encoding"]


async def test_reconcile_model_backs_off_while_source_keeps_failing(monkeypatch: pytest.MonkeyPatch):
    controller, _ = _controller([FailingSource(None)])
    clock = [1000.0]
    monkeypatch.setattr(controller_module, "monotonic", lambda: clock[0])
    interval = MetadataControllerConfig().interval_seconds
    waits = []
    for _ in range(4):
        await controller.reconcile_model(_model())
        waits.append(controller._retry_after["default/llama"] - clock[0])

    assert waits == [0.0, interval, 3 * interval, 7 * interval]


async def test_reconcile_model_caps_backoff_at_refresh_interval(monkeypatch: pytest.MonkeyPatch):
    controller, _ = _controller([FailingSource(None)])
    monkeypatch.setattr(controller_module, "monotonic", lambda: 0.0)
    for _ in range(20):
        await controller.reconcile_model(_model())

    assert controller._retry_after["default/llama"] == MetadataControllerConfig().refresh_interval_seconds


async def test_reconcile_model_resets_backoff_after_success():
    source = FailingSource(None)
    controller, _ = _controller([source])
    await controller.reconcile_model(_model())
    await controller.reconcile_model(_model())
    controller._plugin_sources = [FakeSource(ModelMetadata(context_length=8192))]

    await controller.reconcile_model(_model())

    assert "default/llama" not in controller._consecutive_failures
    assert "default/llama" not in controller._retry_after


async def test_reconcile_reports_progress_after_each_model():
    controller, _ = _controller([FakeSource(ModelMetadata(context_length=8192))])
    controller.list_models_to_refresh = AsyncMock(return_value=[_model(), _model().model_copy(update={"name": "b"})])
    progress = MagicMock()

    await controller.reconcile(on_progress=progress)

    assert progress.call_count == 2


def _secret_response(value: str) -> MagicMock:
    return MagicMock(data=MagicMock(return_value=MagicMock(value=value)))


async def test_provider_api_key_reads_only_the_providers_own_secret():
    controller, _ = _controller([])
    controller._secrets_client = MagicMock(access_secret=AsyncMock(return_value=_secret_response("sk-bedrock")))
    provider = _provider().model_copy(update={"api_key_secret_name": "bedrock-key"})

    assert await controller._ctx.provider_api_key(provider) == "sk-bedrock"
    controller._secrets_client.access_secret.assert_awaited_once_with(workspace="default", name="bedrock-key")


async def test_provider_api_key_is_none_without_a_secret():
    controller, _ = _controller([])
    controller._secrets_client = MagicMock(access_secret=AsyncMock())

    assert await controller._ctx.provider_api_key(_provider()) is None
    controller._secrets_client.access_secret.assert_not_awaited()


async def test_provider_api_key_failure_makes_the_source_unavailable():
    controller, _ = _controller([])
    error = InternalServerError(httpx.Response(500, json={}))
    controller._secrets_client = MagicMock(access_secret=AsyncMock(side_effect=error))
    provider = _provider().model_copy(update={"api_key_secret_name": "bedrock-key"})

    with pytest.raises(SourceUnavailableError):
        await controller._ctx.provider_api_key(provider)


def _serving(served_model_name: str) -> ModelProvider:
    mapping = ServedModelMapping(model_entity_id="default/llama", served_model_name=served_model_name)
    return _provider().model_copy(update={"served_models": [mapping]})


async def test_reconcile_model_fills_reasoning_gaps_from_the_family_table():
    source = FakeSource(ModelMetadata(reasoning=ModelReasoning(effort_levels=["none", "low", "high"])))
    controller, models_client = _controller([source])
    controller._providers["default/nim"] = _serving("nvidia/nemotron-3.5-super-vl-120b-a12b")

    await controller.reconcile_model(_model())

    metadata = _written_metadata(models_client)
    assert metadata.reasoning == ModelReasoning(
        effort_levels=["none", "low", "high"],
        thinking_toggle="enable_thinking",
    )
    assert metadata.sources == ["fake", REASONING_TABLE_SOURCE]


async def test_reconcile_model_writes_table_reasoning_when_no_source_answers():
    controller, models_client = _controller([FakeSource(None)])
    controller._providers["default/nim"] = _serving("nemotron3-5-lightning")

    await controller.reconcile_model(_model())

    metadata = _written_metadata(models_client)
    assert metadata.reasoning == ModelReasoning(thinking_toggle="enable_thinking")
    assert metadata.sources == [REASONING_TABLE_SOURCE]
    assert metadata.refreshed_at is not None


async def test_reconcile_model_does_not_write_table_reasoning_while_a_source_is_failing():
    controller, models_client = _controller([FailingSource(None)])
    controller._providers["default/nim"] = _serving("nemotron3-5-lightning")

    await controller.reconcile_model(_model())

    models_client.update_model.assert_not_awaited()


async def test_reconcile_model_keeps_stored_fields_when_adding_table_reasoning():
    controller, models_client = _controller([FakeSource(None)])
    controller._providers["default/nim"] = _serving("nemotron3-5-lightning")

    await controller.reconcile_model(_model(ModelMetadata(context_length=131072)))

    metadata = _written_metadata(models_client)
    assert metadata.context_length == 131072
    assert metadata.reasoning == ModelReasoning(thinking_toggle="enable_thinking")


async def test_reconcile_model_replaces_stale_table_reasoning():
    stale = ModelMetadata(reasoning=ModelReasoning(effort_levels=["low"]), sources=[REASONING_TABLE_SOURCE])
    controller, models_client = _controller([FakeSource(None)])
    controller._providers["default/nim"] = _serving("nemotron3-5-lightning")

    await controller.reconcile_model(_model(stale))

    assert _written_metadata(models_client).reasoning == ModelReasoning(thinking_toggle="enable_thinking")


async def test_reconcile_model_withdraws_table_reasoning_the_table_no_longer_gives():
    stale = ModelMetadata(reasoning=ModelReasoning(effort_levels=["low"]), sources=[REASONING_TABLE_SOURCE])
    controller, models_client = _controller([FakeSource(None)])
    controller._providers["default/nim"] = _serving("meta/llama-3.1-8b-instruct")

    await controller.reconcile_model(_model(stale))

    metadata = _written_metadata(models_client)
    assert metadata.reasoning is None
    assert metadata.sources == []


async def test_reconcile_model_does_not_write_table_reasoning_when_another_provider_failed():
    controller, models_client = _controller([FailingSource(None)])
    controller._provider_source.fetch = AsyncMock(return_value=None)
    controller._providers["default/nim"] = _serving("nemotron3-5-lightning")
    controller._providers["default/vllm"] = _vllm_serving("nemotron3-5-lightning")

    await controller.reconcile_model(_model(providers=["default/nim", "default/vllm"]))

    models_client.update_model.assert_not_awaited()


def _vllm_serving(served_model_name: str) -> ModelProvider:
    return _serving(served_model_name).model_copy(update={"name": "vllm", "host_url": "http://vllm:8000/v1"})


@pytest.mark.parametrize("nim_source", [FailingSource(None), FakeSource(None)], ids=["source-failing", "source-miss"])
async def test_reconcile_model_keeps_source_metadata_when_only_the_table_answers(nim_source: FakeSource):
    stored = ModelMetadata(context_length=131072, sources=["fake"], refreshed_at=NOW - timedelta(days=2))
    controller, models_client = _controller([nim_source])
    controller._provider_source.fetch = AsyncMock(return_value=None)
    controller._providers["default/vllm"] = _vllm_serving("nemotron3-5-lightning")

    await controller.reconcile_model(_model(stored, providers=["default/nim", "default/vllm"]))

    models_client.update_model.assert_not_awaited()


async def test_reconcile_model_treats_empty_metadata_as_a_miss():
    controller, models_client = _controller([FakeSource(ModelMetadata())])

    await controller.reconcile_model(_model())

    models_client.update_model.assert_not_awaited()
    assert controller.needs_refresh(_model(), NOW) is False
