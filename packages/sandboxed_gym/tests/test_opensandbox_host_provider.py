# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Readiness diagnostics of the OpenSandbox job-host provider.

These need no OpenSandbox SDK: the module keeps its SDK types under ``TYPE_CHECKING`` and builds
the driver lazily, so the provider imports and constructs from a plain checkout.
"""

from __future__ import annotations

import asyncio
import io
import json
import logging
from email.message import Message
from types import SimpleNamespace
from typing import Any
from urllib.error import HTTPError

import pytest
from sandboxed_gym.host.models import (
    GymHostBootstrapFailed,
    GymHostHandle,
    GymHostSpec,
    GymHostVolumeMount,
    render_host_error,
)
from sandboxed_gym.host.opensandbox import OpenSandboxGymHostProvider, _create_options_for_host, host_disk_request_gib
from sandboxed_gym.runtime.agent_bundle import AGENT_BUNDLE_FEATURE

HEALTH_URL = "https://sandbox.example/gym-1/health"
ROLLOUT_URL = "https://sandbox.example/gym-1/rollouts/run"


def _handle() -> GymHostHandle:
    return GymHostHandle(host_id="gym-1", health_url=HEALTH_URL, rollout_url=ROLLOUT_URL)


def _raising(error: Exception):
    def _raise(*args: Any, **kwargs: Any):
        raise error

    return _raise


@pytest.fixture
def provider() -> OpenSandboxGymHostProvider:
    return OpenSandboxGymHostProvider(connection={"domain": "x", "api_key": "k"})


@pytest.mark.parametrize(
    "endpoint, expected",
    [
        ("[2001:db8::1]:8080/proxy/1", "http://[2001:db8::1]:8080/proxy/1"),
        ("http://[2001:db8::1]:8080/proxy/1", "http://[2001:db8::1]:8080/proxy/1"),
    ],
)
def test_opensandbox_routes_preserve_ipv6_authority(endpoint: str, expected: str) -> None:
    provider = OpenSandboxGymHostProvider(connection={"domain": "[2001:db8::1]:8080", "protocol": "http"})

    class Sandbox:
        async def get_endpoint(self, port: int):
            assert port == 8000
            return SimpleNamespace(endpoint=endpoint, headers={"X-Route": "gym"})

    routes = asyncio.run(provider._resolve_routes(Sandbox(), 8000))
    assert routes.health_url == f"{expected}/health"
    assert routes.rollout_url == f"{expected}/rollouts/run"
    assert routes.headers == {"X-Route": "gym"}


def test_readiness_timeout_names_the_url_it_polled(
    provider: OpenSandboxGymHostProvider, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A scheme or port mismatch is otherwise indistinguishable from a slow sandbox.

    The host id alone cannot be turned back into the URL the poll used, so a misconfigured
    protocol reads as "the sandbox is taking too long" and sends the reader to the wrong place.
    """
    handle = GymHostHandle(host_id="gym-1", health_url=HEALTH_URL, rollout_url=ROLLOUT_URL)

    def _refuse(handle: Any) -> dict[str, Any]:
        raise ConnectionRefusedError("connection refused")

    monkeypatch.setattr(provider, "_get_json", _refuse)

    with pytest.raises(TimeoutError) as excinfo:
        asyncio.run(provider.wait_ready(handle, timeout_s=0.01))

    message = str(excinfo.value)
    assert HEALTH_URL in message
    # The underlying error too: knowing which URL was polled is only half of it.
    assert "connection refused" in message


def test_a_created_host_logs_the_urls_it_resolved(
    provider: OpenSandboxGymHostProvider,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """``create_host`` is the only place the resolved URLs are knowable.

    They come back from the SDK's route resolution onto a handle the caller may never print, so
    without this every downstream connectivity failure is a timeout against an address that
    appears nowhere in the logs.
    """
    routes = _Routes(health_url=HEALTH_URL, rollout_url=ROLLOUT_URL, headers={})
    monkeypatch.setattr(provider, "_provider_for_spec", lambda spec: _StubDriver())
    monkeypatch.setattr(provider, "_to_sandbox_spec", lambda spec: spec)
    monkeypatch.setattr(provider, "_resolve_routes", _returning(routes))

    with caplog.at_level(logging.INFO, logger="sandboxed_gym.host.opensandbox"):
        asyncio.run(provider.create_host(_spec()))

    assert HEALTH_URL in caplog.text
    assert ROLLOUT_URL in caplog.text
    assert "gym-1" in caplog.text


class _Routes:
    def __init__(self, *, health_url: str, rollout_url: str, headers: dict[str, str]) -> None:
        self.health_url = health_url
        self.rollout_url = rollout_url
        self.headers = headers


class _ResourceHandle:
    sandbox_id = "gym-1"
    raw = object()


class _StubDriver:
    """Stands in for the OpenSandbox SDK driver, which is the only part needing a real cluster."""

    def __init__(self, created: list[Any] | None = None) -> None:
        self._created = created if created is not None else []

    async def create(self, spec: GymHostSpec) -> _ResourceHandle:
        self._created.append(spec)
        return _ResourceHandle()


def _returning(routes: _Routes):
    async def _resolve(raw: Any, port: int) -> _Routes:
        return routes

    return _resolve


def _spec() -> GymHostSpec:
    return GymHostSpec(
        job_id="job-1",
        runtime_image="example/gym:latest",
        environment_mount=GymHostVolumeMount(pvc_claim="env", mount_path="/job/environment", read_only=True),
        workspace_mount=GymHostVolumeMount(pvc_claim="work", mount_path="/job/work"),
    )


def test_host_size_is_the_create_limit_when_no_cap_is_configured() -> None:
    """The SDK's default limit is 1 CPU / 2Gi. A larger request with that cap is an invalid pod."""
    options = _create_options_for_host({}, {"cpu": "2", "memory": "4Gi"})

    assert options["resource"] == {"cpu": "2", "memory": "4Gi"}


def test_an_empty_memory_string_uses_memory_mib_as_the_limit() -> None:
    """A blank memory key still requests memory_mib, so the limit has to use that size too."""
    options = _create_options_for_host({}, {"cpu": "2", "memory": "", "memory_mib": "4096"})

    assert options["resource"] == {"cpu": "2", "memory": "4096Mi"}


def test_a_set_memory_value_is_kept_when_memory_mib_is_also_present() -> None:
    options = _create_options_for_host({}, {"memory": "4Gi", "memory_mib": "4096"})

    assert options["resource"] == {"memory": "4Gi"}


def test_an_explicit_resource_cap_is_not_replaced_by_the_host_size() -> None:
    options = _create_options_for_host(
        {"resource": {"cpu": "8", "memory": "16Gi"}},
        {"cpu": "2", "memory": "4Gi"},
    )

    assert options["resource"] == {"cpu": "8", "memory": "16Gi"}


def test_no_ephemeral_storage_means_no_disk_request() -> None:
    assert host_disk_request_gib(None, {}) is None
    assert host_disk_request_gib({"cpu": "2"}, {}) is None
    assert host_disk_request_gib({"ephemeral-storage": ""}, {}) is None


def test_an_ephemeral_storage_request_is_whole_gib_rounded_up() -> None:
    assert host_disk_request_gib({"ephemeral-storage": "40Gi"}, {}) == 40
    assert host_disk_request_gib({"ephemeral-storage": "40G"}, {}) == 38


def test_a_disk_request_above_the_operators_own_limit_is_refused_before_create() -> None:
    """Kubernetes rejects a request above its limit, and the create call would only time out."""
    with pytest.raises(ValueError, match="limit it to 30Gi"):
        host_disk_request_gib({"ephemeral-storage": "40Gi"}, {"resource": {"ephemeral-storage": "30Gi"}})
    # Rounding up must not push a request that fits over the limit's exact size either way.
    with pytest.raises(ValueError, match="limit it to 40G"):
        host_disk_request_gib({"ephemeral-storage": "40G"}, {"resource": {"ephemeral-storage": "40G"}})
    assert host_disk_request_gib({"ephemeral-storage": "40Gi"}, {"resource": {"ephemeral-storage": "40Gi"}}) == 40


def test_a_malformed_disk_request_names_the_resource() -> None:
    with pytest.raises(ValueError, match="ephemeral-storage"):
        host_disk_request_gib({"ephemeral-storage": "40 GB"}, {})


def test_the_disk_request_reaches_the_sandbox_spec_with_cpu_and_memory() -> None:
    provider = OpenSandboxGymHostProvider()
    spec = _spec().model_copy(update={"resources": {"cpu": "2", "memory": "4Gi", "ephemeral-storage": "40Gi"}})

    resources = provider._to_sandbox_spec(spec).resources

    assert (resources.cpu, resources.memory_mib, resources.disk_gib) == (2.0, 4096, 40)


def test_a_host_that_reports_a_failed_bootstrap_stops_the_poll_immediately(
    provider: OpenSandboxGymHostProvider,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A bootstrap failure is terminal, so polling it to the readiness deadline reports a timeout.

    The reader then sees "did not become ready" for a host that answered on the first poll and
    said exactly what was wrong.
    """
    handle = GymHostHandle(host_id="gym-1", health_url=HEALTH_URL, rollout_url=ROLLOUT_URL)
    polls = 0

    def _failed(handle: Any) -> dict[str, Any]:
        nonlocal polls
        polls += 1
        return {
            "status": "failed",
            "error": {
                "code": "bootstrap_failed",
                "message": "the policy endpoint rejected the configured credential (HTTP 401)",
                "host_output_tail": ["Traceback (most recent call last):"],
            },
        }

    monkeypatch.setattr(provider, "_get_json", _failed)

    with pytest.raises(GymHostBootstrapFailed) as excinfo:
        asyncio.run(provider.wait_ready(handle, timeout_s=30))

    assert polls == 1
    message = str(excinfo.value)
    assert "gym-1" in message
    assert "rejected the configured credential (HTTP 401)" in message
    assert "Traceback (most recent call last):" in message


def test_a_503_health_response_keeps_the_body_it_carried(
    provider: OpenSandboxGymHostProvider,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The host reports a failed bootstrap as 503, so discarding that body discards the diagnosis."""
    body = json.dumps({"status": "failed", "error": {"message": "boom"}}).encode("utf-8")
    error = HTTPError(HEALTH_URL, 503, "Service Unavailable", Message(), io.BytesIO(body))
    monkeypatch.setattr("sandboxed_gym.host.opensandbox.open_host", _raising(error))

    assert provider._get_json(_handle()) == {"status": "failed", "error": {"message": "boom"}}


def test_a_503_health_response_without_a_body_still_reads_as_starting(
    provider: OpenSandboxGymHostProvider,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The sandbox proxy 503s before the host exists at all, with no JSON of its own."""
    error = HTTPError(HEALTH_URL, 503, "Service Unavailable", Message(), io.BytesIO(b"<html>no route</html>"))
    monkeypatch.setattr("sandboxed_gym.host.opensandbox.open_host", _raising(error))

    assert provider._get_json(_handle()) == {"status": "starting"}


def test_a_rendered_error_keeps_every_line_the_host_sent() -> None:
    """The host bounds the tail against its own response budget before sending it.

    A second, smaller bound here would silently drop diagnostics that already survived the wire,
    which is the opposite of what shipping them was for.
    """
    tail = [f"line {index}" for index in range(80)]

    rendered = render_host_error({"code": "bootstrap_failed", "host_output_tail": tail})

    assert "line 0" in rendered
    assert "line 79" in rendered
    assert "(80 lines)" in rendered


BUNDLE = {"image": "nvcr.io/x/codex:1", "installer": "/install", "entrypoint": "bin/codex"}


@pytest.mark.parametrize(
    ("agent_bundle", "health"),
    [
        (BUNDLE, {"status": "ready", "features": [AGENT_BUNDLE_FEATURE]}),
        (None, {"status": "ready"}),  # an older host image is fine when no bundle is configured
    ],
    ids=["bundle-supported", "no-bundle"],
)
def test_a_ready_host_passes_when_it_handles_the_configured_bundle(
    agent_bundle: dict[str, str] | None, health: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    provider = OpenSandboxGymHostProvider(connection={"domain": "x", "api_key": "k"}, agent_bundle=agent_bundle)
    monkeypatch.setattr(provider, "_get_json", lambda handle: health)

    asyncio.run(provider.wait_ready(_handle(), timeout_s=30))


class _Config:
    def get_base_url(self) -> str:
        return "http://opensandbox:8080/v1"

    def get_api_key(self) -> str:
        return "k"


def test_a_server_without_the_bundle_extension_is_refused_before_create(monkeypatch: pytest.MonkeyPatch) -> None:
    """A stock server ignores the extension and would start the host with no agent."""
    import sandboxed_gym.backends._opensandbox_driver as driver
    import sandboxed_gym.host.opensandbox as host

    provider = OpenSandboxGymHostProvider(connection={"domain": "x", "api_key": "k"}, agent_bundle=BUNDLE)
    created: list[Any] = []
    requests: list[Any] = []
    monkeypatch.setattr(driver, "connection_config", lambda connection: _Config())
    monkeypatch.setattr(provider, "_provider_for_spec", lambda spec: _StubDriver(created))
    monkeypatch.setattr(provider, "_to_sandbox_spec", lambda spec: spec)
    monkeypatch.setattr(provider, "_resolve_routes", _returning(_Routes(health_url="", rollout_url="", headers={})))

    def _health(body: dict[str, Any] | None):
        def _urlopen(request: Any, timeout: float):
            requests.append(request)
            if body is None:
                raise HTTPError(request.full_url, 404, "Not Found", Message(), io.BytesIO())
            return io.BytesIO(json.dumps(body).encode())

        return _urlopen

    monkeypatch.setattr(host, "urlopen", _health({"features": ["compose-services", "agent-bundle"]}))
    asyncio.run(provider.create_host(_spec()))
    assert len(created) == 1
    assert requests[0].full_url == "http://opensandbox:8080/v1/nemo-ext/health"
    assert requests[0].get_header("Open-sandbox-api-key") == "k"

    for body, found in [({"features": [AGENT_BUNDLE_FEATURE]}, "['agent_bundle']"), (None, "returned 404")]:
        monkeypatch.setattr(host, "urlopen", _health(body))
        with pytest.raises(GymHostBootstrapFailed, match="opensandbox.composeServices.enabled") as excinfo:
            asyncio.run(provider.create_host(_spec()))
        assert found in str(excinfo.value)
    assert len(created) == 1


@pytest.mark.parametrize("features", [None, [], ["something_else"]])
def test_a_host_image_without_bundle_support_fails_fast(
    features: list[str] | None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An older host image ignores the bundle, so its Gym would install a different CLI at the first rollout."""
    provider = OpenSandboxGymHostProvider(connection={"domain": "x", "api_key": "k"}, agent_bundle=BUNDLE)
    polls = 0

    def _ready(handle: Any) -> dict[str, Any]:
        nonlocal polls
        polls += 1
        return {"status": "ready"} if features is None else {"status": "ready", "features": features}

    monkeypatch.setattr(provider, "_get_json", _ready)

    with pytest.raises(GymHostBootstrapFailed, match="without agent bundle support") as excinfo:
        asyncio.run(provider.wait_ready(_handle(), timeout_s=30))

    assert polls == 1
    assert "bin/codex" in str(excinfo.value)


@pytest.mark.parametrize("actual", [None, "b" * 40, "a" * 40])
def test_configured_gym_revision_is_checked_at_readiness(monkeypatch, actual):
    provider = OpenSandboxGymHostProvider(connection={"domain": "x", "api_key": "k"}, required_gym_revision="a" * 40)
    health = {"status": "ready"}
    if actual:
        health["gym_revision"] = actual
    monkeypatch.setattr(provider, "_get_json", lambda handle: health)
    if actual == "a" * 40:
        asyncio.run(provider.wait_ready(_handle(), timeout_s=30))
    else:
        with pytest.raises(GymHostBootstrapFailed, match="Gym revision"):
            asyncio.run(provider.wait_ready(_handle(), timeout_s=30))
