# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Tests for the OpenSandbox episode driver's translation layer.

The driver replaces NeMo-Gym's 1541-line provider with the seven operations the episode backend
actually uses. Provisioning a real sandbox needs a cluster, so what is covered here is the part
that carries judgement and would otherwise be unverified: how typed resources, exec identity,
command output and lifecycle status map onto the SDK's shapes.
"""

from __future__ import annotations

import importlib
import importlib.util
from collections.abc import Mapping
from datetime import timedelta
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock

import pytest
import sandboxed_gym.job_reaper as job_reaper
from sandboxed_gym.backends._opensandbox_driver import (
    _SANDBOX_CREATE_ATTEMPT_ID_METADATA_KEY,
    _STATUS_ALIASES,
    CREATE_REQUEST_HEADROOM_S,
    OpenSandboxDriver,
    _exec_identity,
    _extensions,
    _joined_output,
    _resource_limits,
    _resource_requests,
)
from sandboxed_gym.backends.base import EpisodeBackendError, UnsupportedEpisodeOperationError
from sandboxed_gym.config import JOB_ID_METADATA_KEY, EgressAllowlist
from sandboxed_gym.egress import build_egress_policy
from sandboxed_gym.execd import EXECD_ACCESS_TOKEN_ENV, EXECD_ACCESS_TOKEN_HEADER
from sandboxed_gym.sandbox_types import SandboxHandle, SandboxResources, SandboxSpec, SandboxStatus

requires_opensandbox = pytest.mark.skipif(
    importlib.util.find_spec("opensandbox") is None,
    reason="needs the OpenSandbox SDK; install the `opensandbox` extra to run",
)
# The driver imports the SDK inside its methods, so it has no name of its own for a test to patch.
replaces_sdk_entry_points = pytest.mark.allow_shared_patch(
    "opensandbox.sandbox.Sandbox.create",
    "opensandbox.sandbox.Sandbox.connect",
    "opensandbox.manager.SandboxManager.create",
)


def spec_with(**resources: object) -> SandboxSpec:
    return SandboxSpec(image="img:1", resources=SandboxResources(**resources))  # ty: ignore[invalid-argument-type]


def test_configured_resource_limits_are_forwarded_as_strings() -> None:
    # `resource` is the hard cap, separate from the scheduling requests. Values arrive from
    # operator YAML, so ints must survive as the strings the SDK expects.
    assert _resource_limits({"resource": {"cpu": 4, "memory": "12Gi"}}) == {"cpu": "4", "memory": "12Gi"}


def test_absent_resource_limits_are_none_rather_than_empty() -> None:
    # None lets the SDK apply its own default; an empty dict would be forwarded as a real,
    # zero-valued limit set.
    assert _resource_limits({}) is None
    assert _resource_limits({"resource": {}}) is None


def test_resources_map_onto_the_sdk_kubernetes_style_strings() -> None:
    # The SDK documents this format: cpu in millicores, memory with a binary suffix, gpu as a
    # count. Fractional CPU is the case worth pinning -- 0.5 cores is 500m, not "0.5".
    requests = _resource_requests(spec_with(cpu=0.5, memory_mib=2048, disk_gib=10, gpu=2))

    assert requests == {"cpu": "500m", "memory": "2048Mi", "ephemeral-storage": "10Gi", "gpu": "2"}


def test_unset_resources_are_omitted_rather_than_sent_as_zero() -> None:
    # A zero request is not the same as no request: it would pin the episode to nothing.
    assert _resource_requests(spec_with()) == {}


def test_a_gpu_type_request_is_refused_rather_than_dropped() -> None:
    """There is no documented request key for a device model.

    Dropping it silently would grade the episode on whatever GPU it happened to land on, which is
    the downgrade the backend contract forbids.
    """
    with pytest.raises(UnsupportedEpisodeOperationError, match="GPU type"):
        _resource_requests(spec_with(gpu=1, gpu_type="a100"))


@pytest.mark.parametrize(("user", "expected"), [(None, {}), (1000, {"uid": 1000}), ("1000", {"uid": 1000})])
def test_numeric_users_reach_the_sdk_as_a_uid(user: str | int | None, expected: dict[str, int]) -> None:
    assert _exec_identity(user) == expected


def test_a_named_user_is_refused_rather_than_guessed() -> None:
    # Resolving a name needs the image's passwd database; running as the wrong id is a silent
    # privilege change either way.
    with pytest.raises(UnsupportedEpisodeOperationError, match="numeric uid"):
        _exec_identity("root")


def _sdk_messages(*texts: str) -> list[Any]:
    OutputMessage = getattr(importlib.import_module("opensandbox.models.execd"), "OutputMessage")
    return [OutputMessage(text=text, timestamp=0) for text in texts]


def _driver_with_sandbox(sandbox: object) -> tuple[OpenSandboxDriver, SandboxHandle]:
    return OpenSandboxDriver(), SandboxHandle(sandbox_id="sandbox-1", provider_name="opensandbox", raw=sandbox)


@requires_opensandbox
@pytest.mark.parametrize(
    ("texts", "expected"),
    [
        (("b23e3df7bafd4529a159b7429c8a220e",), "b23e3df7bafd4529a159b7429c8a220e"),
        (("a", "b"), "a\nb"),
        (("a", "\n", "b"), "a\n\nb"),
        (("\n",), ""),
    ],
    ids=["single-line", "multiple-lines", "blank-line", "only-a-blank-line"],
)
def test_output_is_the_message_text_rejoined_into_lines(texts: tuple[str, ...], expected: str) -> None:
    """execd sends one message per line with its terminator stripped, and a blank line as ``"\\n"``.

    These are the shapes a live OpenSandbox 0.1.16 server returned for ``echo <nonce>``,
    ``printf 'a\\nb\\n'``, ``printf 'a\\n\\nb\\n'`` and a bare ``echo``. Reading any field but
    ``text`` leaks the message model's repr, timestamp included, into the stdout callers compare
    against. A bare ``echo`` did write output, so it is ``""``, not ``None``.
    """
    assert _joined_output(_sdk_messages(*texts)) == expected


@requires_opensandbox
@pytest.mark.parametrize("empty", [None, [], [""]], ids=["absent", "no-messages", "empty-message"])
def test_absent_output_is_none_not_an_empty_string(empty: list[str] | None) -> None:
    # The contract's `stdout`/`stderr` are optional, and callers distinguish "no output" from
    # "empty output" when deciding whether a command said anything.
    messages = None if empty is None else _sdk_messages(*empty)
    assert _joined_output(messages) is None


@requires_opensandbox
async def test_exec_returns_stdout_and_stderr_text_from_the_sdk_execution() -> None:
    from types import SimpleNamespace

    execd = importlib.import_module("opensandbox.models.execd")
    execution = execd.Execution(
        logs=execd.ExecutionLogs(stdout=_sdk_messages("out-1", "out-2"), stderr=_sdk_messages("err")),
        exit_code=0,
    )

    async def run(command: str, opts: object) -> object:
        return execution

    driver, handle = _driver_with_sandbox(SimpleNamespace(commands=SimpleNamespace(run=run)))

    result = await driver.exec(handle, "anything")

    assert (result.stdout, result.stderr, result.return_code) == ("out-1\nout-2", "err", 0)


@requires_opensandbox
@pytest.mark.parametrize(
    ("state", "expected"),
    [
        ("Pending", SandboxStatus.STARTING),
        ("Running", SandboxStatus.RUNNING),
        ("Terminated", SandboxStatus.STOPPED),
        ("Failed", SandboxStatus.ERROR),
        ("Paused", SandboxStatus.UNKNOWN),
    ],
)
async def test_status_maps_the_sdk_lifecycle_state(state: str, expected: SandboxStatus) -> None:
    """The SDK reports lifecycle as ``SandboxInfo.status.state``, capitalised (``"Running"``).

    ``status`` itself is a model; matching its repr, or its free-form ``reason``, reads a live
    sandbox as ``unknown``.
    """
    from types import SimpleNamespace

    SdkSandboxStatus = getattr(importlib.import_module("opensandbox.models.sandboxes"), "SandboxStatus")

    async def get_info() -> object:
        return SimpleNamespace(status=SdkSandboxStatus(state=state, reason="SOME_REASON"))

    driver, handle = _driver_with_sandbox(SimpleNamespace(get_info=get_info))

    assert await driver.status(handle) == expected


def test_every_status_alias_maps_onto_a_real_contract_status() -> None:
    # The alias table exists because the SDK's vocabulary is wider than the contract's. A typo
    # here would resolve to UNKNOWN at runtime and look like a dead sandbox.
    assert all(isinstance(value, SandboxStatus) for value in _STATUS_ALIASES.values())
    assert "running" not in _STATUS_ALIASES, "statuses that already match must not be aliased"


@requires_opensandbox
@replaces_sdk_entry_points
async def test_destroy_sandboxes_matching_lists_every_page_and_kills_each(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from types import SimpleNamespace

    SandboxManager = getattr(importlib.import_module("opensandbox.manager"), "SandboxManager")

    manager = SimpleNamespace(
        filters=[],
        killed=[],
        closed=False,
    )

    async def list_sandbox_infos(sandbox_filter: object) -> object:
        manager.filters.append(sandbox_filter)
        page = getattr(sandbox_filter, "page")
        return SimpleNamespace(
            sandbox_infos=[SimpleNamespace(id=f"orphan-{page}")],
            pagination=SimpleNamespace(has_next_page=page == 1),
        )

    async def kill_sandbox(sandbox_id: str) -> None:
        manager.killed.append(sandbox_id)

    async def close() -> None:
        manager.closed = True

    manager.list_sandbox_infos = list_sandbox_infos
    manager.kill_sandbox = kill_sandbox
    manager.close = close

    async def create_manager(*, connection_config: object) -> object:
        return manager

    monkeypatch.setattr(SandboxManager, "create", create_manager)

    metadata = {_SANDBOX_CREATE_ATTEMPT_ID_METADATA_KEY: "create-1"}
    removed = await OpenSandboxDriver().destroy_sandboxes_matching(metadata)

    assert removed == ("orphan-1", "orphan-2")
    assert manager.killed == ["orphan-1", "orphan-2"]
    assert [sandbox_filter.metadata for sandbox_filter in manager.filters] == [
        metadata,
        metadata,
    ]
    assert manager.closed is True


@requires_opensandbox
@replaces_sdk_entry_points
async def test_destroy_sandboxes_matching_keeps_going_when_one_kill_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """One sandbox the control plane already dropped must not spare the rest."""
    from types import SimpleNamespace

    SandboxManager = getattr(importlib.import_module("opensandbox.manager"), "SandboxManager")

    manager = SimpleNamespace(killed=[])

    async def list_sandbox_infos(sandbox_filter: object) -> object:
        return SimpleNamespace(
            sandbox_infos=[SimpleNamespace(id="gone"), SimpleNamespace(id="live")],
            pagination=SimpleNamespace(has_next_page=False),
        )

    async def kill_sandbox(sandbox_id: str) -> None:
        if sandbox_id == "gone":
            raise RuntimeError("already terminated")
        manager.killed.append(sandbox_id)

    async def close() -> None:
        return None

    manager.list_sandbox_infos = list_sandbox_infos
    manager.kill_sandbox = kill_sandbox
    manager.close = close

    async def create_manager(*, connection_config: object) -> object:
        return manager

    monkeypatch.setattr(SandboxManager, "create", create_manager)

    removed = await OpenSandboxDriver().destroy_sandboxes_matching({"nemo-rl-job-id": "rl-1"})

    assert manager.killed == ["live"]
    assert removed == ("live",)


@requires_opensandbox
async def test_destroy_sandboxes_matching_refuses_an_empty_selector() -> None:
    with pytest.raises(ValueError, match="at least one metadata selector"):
        await OpenSandboxDriver().destroy_sandboxes_matching({})


@requires_opensandbox
@replaces_sdk_entry_points
async def test_create_reclaims_only_its_creation_id(monkeypatch: pytest.MonkeyPatch) -> None:
    Sandbox = getattr(importlib.import_module("opensandbox"), "Sandbox")

    driver = OpenSandboxDriver()
    captured_metadata: dict[str, str] = {}
    cleanup_filters: list[dict[str, str]] = []

    async def fail_create(image: str, **kwargs: object) -> object:
        captured_metadata.update(cast(Mapping[str, str], kwargs["metadata"]))
        raise RuntimeError("create failed")

    async def cleanup(metadata: Mapping[str, str]) -> tuple[str, ...]:
        cleanup_filters.append(dict(metadata))
        return ("orphan-1",)

    monkeypatch.setattr(Sandbox, "create", staticmethod(fail_create))
    monkeypatch.setattr(driver, "destroy_sandboxes_matching", cleanup)

    with pytest.raises(RuntimeError, match="create failed"):
        await driver.create(SandboxSpec(image="img:1", metadata={"existing": "value"}))

    create_attempt_id = captured_metadata[_SANDBOX_CREATE_ATTEMPT_ID_METADATA_KEY]
    assert len(create_attempt_id) == 32
    assert captured_metadata["existing"] == "value"
    assert cleanup_filters == [{_SANDBOX_CREATE_ATTEMPT_ID_METADATA_KEY: create_attempt_id}]


@requires_opensandbox
@replaces_sdk_entry_points
async def test_cleanup_failure_does_not_mask_create_failure(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    Sandbox = getattr(importlib.import_module("opensandbox"), "Sandbox")

    driver = OpenSandboxDriver()

    async def fail_create(image: str, **kwargs: object) -> object:
        raise RuntimeError("create failed")

    async def fail_cleanup(metadata: Mapping[str, str]) -> tuple[str, ...]:
        raise RuntimeError("cleanup failed")

    monkeypatch.setattr(Sandbox, "create", staticmethod(fail_create))
    monkeypatch.setattr(driver, "destroy_sandboxes_matching", fail_cleanup)

    with caplog.at_level("ERROR", logger="sandboxed_gym.backends._opensandbox_driver"):
        with pytest.raises(RuntimeError, match="create failed"):
            await driver.create(SandboxSpec(image="img:1"))

    assert "failed to reconcile sandbox create attempt" in caplog.text


@requires_opensandbox
@replaces_sdk_entry_points
async def test_create_passes_the_configured_cap_and_the_episode_requests_separately(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # What this guards is the wiring, not the translation `_resource_limits` already covers.
    # `resource` is the operator's hard cap and `resource_requests` is what the episode is
    # scheduled with; they are separate SDK arguments. Pinning only the cap would still pass if
    # the two were collapsed back into one, which is the shape the original bug took.
    from types import SimpleNamespace

    Sandbox = getattr(importlib.import_module("opensandbox"), "Sandbox")

    driver = OpenSandboxDriver(create={"resource": {"cpu": 4, "memory": "12Gi"}})
    captured: dict[str, object] = {}

    async def capture_create(image: str, **kwargs: object) -> object:
        captured.update(kwargs)
        return SimpleNamespace(id="sandbox-1")

    monkeypatch.setattr(Sandbox, "create", staticmethod(capture_create))

    handle = await driver.create(spec_with(cpu=0.5))

    assert handle.sandbox_id == "sandbox-1"
    assert captured["resource"] == {"cpu": "4", "memory": "12Gi"}
    assert captured["resource_requests"] == {"cpu": "500m"}
    assert captured["extensions"] is None


@requires_opensandbox
@replaces_sdk_entry_points
async def test_create_forwards_the_configured_server_extensions(monkeypatch: pytest.MonkeyPatch) -> None:
    from types import SimpleNamespace

    Sandbox = getattr(importlib.import_module("opensandbox"), "Sandbox")
    driver = OpenSandboxDriver(create={"extensions": {"bootstrap.execd.isolation": "enable"}})
    captured: dict[str, object] = {}

    async def capture_create(image: str, **kwargs: object) -> object:
        captured.update(kwargs)
        return SimpleNamespace(id="sandbox-1")

    monkeypatch.setattr(Sandbox, "create", staticmethod(capture_create))

    await driver.create(spec_with())

    assert captured["extensions"] == {"bootstrap.execd.isolation": "enable"}


@requires_opensandbox
@replaces_sdk_entry_points
async def test_create_sends_the_operators_and_the_hosts_extensions_together(monkeypatch: pytest.MonkeyPatch) -> None:
    # The Docker-enabled host's isolation comes from the operator; an agent bundle comes from the host provider.
    # A deployment can use both, and the SDK takes a single extensions argument.
    from types import SimpleNamespace

    Sandbox = getattr(importlib.import_module("opensandbox"), "Sandbox")
    driver = OpenSandboxDriver(create={"extensions": {"bootstrap.execd.isolation": "enable"}})
    captured: dict[str, object] = {}

    async def capture_create(image: str, **kwargs: object) -> object:
        captured.update(kwargs)
        return SimpleNamespace(id="sandbox-1")

    monkeypatch.setattr(Sandbox, "create", staticmethod(capture_create))

    await driver.create(SandboxSpec(image="img:1", provider_options={"extensions": {"agent-bundle": "{}"}}))

    assert captured["extensions"] == {"bootstrap.execd.isolation": "enable", "agent-bundle": "{}"}


def test_an_extension_both_the_operator_and_the_host_set_is_refused() -> None:
    spec = SandboxSpec(image="img:1", provider_options={"extensions": {"agent-bundle": "{}"}})

    with pytest.raises(ValueError, match="agent-bundle"):
        _extensions({"extensions": {"agent-bundle": "{}"}}, spec)


class _FakeSandbox:
    """Mirrors the SDK object: the ID is a local attribute, ``get_info`` is a round trip."""

    def __init__(self, sandbox_id: str, connection_config: object) -> None:
        self.id = sandbox_id
        self.connection_config = connection_config
        self.closed = False

    async def get_info(self) -> object:
        raise AssertionError("the sandbox ID is local; reading it must not call the control plane")

    async def close(self) -> None:
        self.closed = True


def _create_capturing_connection_config(captured: dict[str, object]):
    async def create(image: str, **kwargs: object) -> object:
        captured["connection_config"] = kwargs["connection_config"]
        created = _FakeSandbox("sb-1", kwargs["connection_config"])
        captured["created"] = created
        return created

    return staticmethod(create)


def _connect_capturing_connection_config(captured: dict[str, object]):
    async def connect(sandbox_id: str, **kwargs: object) -> object:
        captured["connect_kwargs"] = kwargs
        reattached = _FakeSandbox(sandbox_id, kwargs["connection_config"])
        captured["reattached"] = reattached
        return reattached

    return staticmethod(connect)


def _patch_sdk(monkeypatch: pytest.MonkeyPatch, captured: dict[str, object]) -> None:
    Sandbox = getattr(importlib.import_module("opensandbox"), "Sandbox")
    monkeypatch.setattr(Sandbox, "create", _create_capturing_connection_config(captured))
    monkeypatch.setattr(Sandbox, "connect", _connect_capturing_connection_config(captured))


@requires_opensandbox
@replaces_sdk_entry_points
async def test_create_keeps_its_request_open_for_the_whole_ready_wait(monkeypatch: pytest.MonkeyPatch) -> None:
    """The server holds the create POST until the pod is Running.

    The SDK's own per-request default is 30s, so with ``ready_timeout_s`` above that a cold node's
    image pull is cut off client-side and the sandbox it just created is destroyed. The headroom
    is for the response itself: the server answers only once the pod is Running.
    """
    captured: dict[str, object] = {}
    _patch_sdk(monkeypatch, captured)

    await OpenSandboxDriver().create(SandboxSpec(image="img:1", ready_timeout_s=900))

    assert getattr(captured["connection_config"], "request_timeout").total_seconds() == 900 + CREATE_REQUEST_HEADROOM_S


@requires_opensandbox
@replaces_sdk_entry_points
async def test_the_long_create_timeout_does_not_outlive_the_create_call(monkeypatch: pytest.MonkeyPatch) -> None:
    """Every later SDK client is built from the sandbox's connection.

    Left as created, exec, file and destroy calls against a stalled control plane would wait the
    whole ready wait instead of the configured request timeout.
    """
    captured: dict[str, object] = {}
    _patch_sdk(monkeypatch, captured)

    handle = await OpenSandboxDriver().create(SandboxSpec(image="img:1", ready_timeout_s=900))

    assert handle.raw is captured["reattached"]
    assert handle.sandbox_id == "sb-1"
    connect_kwargs = cast(Mapping[str, object], captured["connect_kwargs"])
    assert getattr(connect_kwargs["connection_config"], "request_timeout").total_seconds() == 30
    assert connect_kwargs["skip_health_check"] is True
    assert cast(_FakeSandbox, captured["created"]).closed is True


@requires_opensandbox
@replaces_sdk_entry_points
async def test_a_failed_reattach_keeps_the_created_sandbox(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """A sandbox that took minutes to create is worth more than a tighter timeout on its later calls."""
    captured: dict[str, object] = {}
    _patch_sdk(monkeypatch, captured)
    Sandbox = getattr(importlib.import_module("opensandbox"), "Sandbox")

    async def refuse(sandbox_id: str, **kwargs: object) -> object:
        raise RuntimeError("endpoint lookup failed")

    monkeypatch.setattr(Sandbox, "connect", staticmethod(refuse))

    handle = await OpenSandboxDriver().create(SandboxSpec(image="img:1", ready_timeout_s=900))

    assert handle.raw is captured["created"]
    assert cast(_FakeSandbox, captured["created"]).closed is False
    assert "keeps its create-time request timeout" in caplog.text


@requires_opensandbox
@replaces_sdk_entry_points
async def test_an_operator_connection_is_not_reattached(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: dict[str, object] = {}
    _patch_sdk(monkeypatch, captured)

    handle = await OpenSandboxDriver(connection={"request_timeout_s": 120}).create(
        SandboxSpec(image="img:1", ready_timeout_s=900)
    )

    assert handle.raw is captured["created"]
    assert "connect_kwargs" not in captured


@requires_opensandbox
@replaces_sdk_entry_points
async def test_an_operator_request_timeout_is_used_as_given(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: dict[str, object] = {}
    _patch_sdk(monkeypatch, captured)

    driver = OpenSandboxDriver(connection={"request_timeout_s": 120})
    await driver.create(SandboxSpec(image="img:1", ready_timeout_s=900))

    assert getattr(captured["connection_config"], "request_timeout").total_seconds() == 120


@requires_opensandbox
@replaces_sdk_entry_points
async def test_a_create_cut_off_by_the_sdk_request_timeout_names_the_timeout_and_the_knob(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The SDK raises ``Request timed out:`` with no detail, which reads as a dead server."""
    Sandbox = getattr(importlib.import_module("opensandbox"), "Sandbox")
    SandboxTimeoutException = getattr(importlib.import_module("opensandbox.exceptions"), "SandboxTimeoutException")

    async def time_out(image: str, **kwargs: object) -> object:
        raise SandboxTimeoutException("Request timed out:")

    async def no_orphans(metadata: Mapping[str, str]) -> tuple[str, ...]:
        return ()

    monkeypatch.setattr(Sandbox, "create", staticmethod(time_out))
    driver = OpenSandboxDriver(connection={"request_timeout_s": 30})
    monkeypatch.setattr(driver, "destroy_sandboxes_matching", no_orphans)

    with pytest.raises(EpisodeBackendError, match=r"request timeout of 30s.*connection\.request_timeout_s") as info:
        await driver.create(SandboxSpec(image="img:1", ready_timeout_s=900))

    assert isinstance(info.value.__cause__, SandboxTimeoutException)


# --------------------------------------------------------------------------------------------
# execd access token. These take a fake SDK through the driver's `sdk` argument, so they run
# without the OpenSandbox SDK installed.
# --------------------------------------------------------------------------------------------


class _RecordingSdk:
    """Stands in for the SDK classes the driver creates and connects sandboxes with."""

    def __init__(self) -> None:
        self.creates: list[dict[str, object]] = []
        self.connects: list[dict[str, object]] = []
        recorder = self

        class ConnectionConfig:
            def __init__(self, **kwargs: object) -> None:
                self.headers = dict(cast(Mapping[str, str], kwargs.get("headers", {})))
                self.request_timeout = kwargs.get("request_timeout", timedelta(seconds=30))

        class Sandbox:
            @staticmethod
            async def create(image: str, **kwargs: object) -> object:
                recorder.creates.append(kwargs)
                return _FakeSandbox(f"sb-{len(recorder.creates)}", kwargs["connection_config"])

            @staticmethod
            async def connect(sandbox_id: str, **kwargs: object) -> object:
                recorder.connects.append(kwargs)
                return _FakeSandbox(sandbox_id, kwargs["connection_config"])

        class SandboxTimeoutException(Exception):
            pass

        self.classes = {
            "Sandbox": Sandbox,
            "ConnectionConfig": ConnectionConfig,
            "SandboxTimeoutException": SandboxTimeoutException,
        }

    def driver(self, **options: Mapping[str, object]) -> OpenSandboxDriver:
        return OpenSandboxDriver(sdk=self.classes, **options)


async def test_execd_gets_a_token_that_only_the_sandboxs_own_connection_sends() -> None:
    sdk = _RecordingSdk()
    driver = sdk.driver()

    await driver.create(SandboxSpec(image="img:1", env={"A": "1"}))

    sent = sdk.creates[0]
    env = cast(Mapping[str, str], sent["env"])
    token = env[EXECD_ACCESS_TOKEN_ENV]
    assert len(token) >= 32
    assert env == {"A": "1", EXECD_ACCESS_TOKEN_ENV: token}
    assert getattr(sent["connection_config"], "headers") == {EXECD_ACCESS_TOKEN_HEADER: token}
    # Listing and orphan cleanup use the driver's own connection, which carries no sandbox's token.
    assert getattr(driver._connection_config, "headers") == {}
    assert token not in str(sent["metadata"])


async def test_every_sandbox_gets_its_own_execd_token() -> None:
    sdk = _RecordingSdk()
    driver = sdk.driver()

    await driver.create(SandboxSpec(image="img:1"))
    await driver.create(SandboxSpec(image="img:1"))

    tokens = [cast(Mapping[str, str], create["env"])[EXECD_ACCESS_TOKEN_ENV] for create in sdk.creates]
    assert tokens[0] != tokens[1]


async def test_a_spec_cannot_choose_its_sandboxs_execd_token() -> None:
    sdk = _RecordingSdk()

    await sdk.driver().create(SandboxSpec(image="img:1", env={EXECD_ACCESS_TOKEN_ENV: "chosen"}))

    sent = sdk.creates[0]
    token = cast(Mapping[str, str], sent["env"])[EXECD_ACCESS_TOKEN_ENV]
    assert token != "chosen"
    assert getattr(sent["connection_config"], "headers") == {EXECD_ACCESS_TOKEN_HEADER: token}


async def test_the_reattached_connection_keeps_the_sandboxs_execd_token() -> None:
    """A long ready wait reattaches under the configured timeout; losing the token there would break every exec."""
    sdk = _RecordingSdk()

    handle = await sdk.driver().create(SandboxSpec(image="img:1", ready_timeout_s=900))

    token = cast(Mapping[str, str], sdk.creates[0]["env"])[EXECD_ACCESS_TOKEN_ENV]
    reattached = sdk.connects[0]["connection_config"]
    assert getattr(reattached, "headers") == {EXECD_ACCESS_TOKEN_HEADER: token}
    assert getattr(reattached, "request_timeout").total_seconds() == 30
    assert getattr(handle.raw, "connection_config") is reattached


@requires_opensandbox
@replaces_sdk_entry_points
async def test_an_open_create_can_be_rolled_back_by_the_jobs_reaper(monkeypatch: pytest.MonkeyPatch) -> None:
    """The reaper must reach a sandbox whose create request has not returned, by that create's attempt id."""
    Sandbox = getattr(importlib.import_module("opensandbox"), "Sandbox")
    driver = OpenSandboxDriver()
    seen_while_open: dict[str, tuple[str | None, job_reaper.Rollback]] = {}
    cleanup_filters: list[dict[str, str]] = []

    async def create_while_reaper_looks(image: str, **kwargs: object) -> object:
        seen_while_open.update(job_reaper._CREATES_IN_FLIGHT)
        raise RuntimeError("cancelled")

    async def cleanup(metadata: Mapping[str, str]) -> tuple[str, ...]:
        cleanup_filters.append(dict(metadata))
        return ()

    monkeypatch.setattr(Sandbox, "create", staticmethod(create_while_reaper_looks))
    monkeypatch.setattr(driver, "destroy_sandboxes_matching", cleanup)

    with pytest.raises(RuntimeError, match="cancelled"):
        await driver.create(SandboxSpec(image="img:1", metadata={JOB_ID_METADATA_KEY: "eval-1"}))

    [(attempt_id, (job_id, rollback))] = seen_while_open.items()
    assert job_id == "eval-1"
    assert job_reaper._CREATES_IN_FLIGHT == {}
    cleanup_filters.clear()
    await rollback()
    assert cleanup_filters == [{_SANDBOX_CREATE_ATTEMPT_ID_METADATA_KEY: attempt_id}]


def test_episode_limits_default_to_typed_requests_and_cannot_undercut_them():
    requests = _resource_requests(spec_with(cpu=2, memory_mib=8192, disk_gib=20))
    assert _resource_limits({}, requests) == requests
    assert _resource_limits({"resource": {"cpu": "3"}}, requests) == {**requests, "cpu": "3"}
    for name, limit in (("cpu", "1999m"), ("memory", "7Gi"), ("ephemeral-storage", "19Gi")):
        with pytest.raises(ValueError, match=name):
            _resource_limits({"resource": {name: limit}}, requests)

    with pytest.raises(ValueError, match="exceeds cap"):
        _resource_limits({"resource": {"cpu": "4"}}, requests, {"cpu": "3"})


def test_the_default_disk_limit_follows_the_operators_cap_and_setting() -> None:
    caps = {"cpu": "8", "memory": "32Gi"}
    defaults = {"cpu": "1", "memory": "2Gi"}
    assert _resource_limits({}, {}, caps | {"ephemeral-storage": "5Gi"}) == defaults | {"ephemeral-storage": "5Gi"}
    configured = {"ephemeral-storage": "40Gi"}
    assert _resource_limits({"resource": configured}, {}, caps | {"ephemeral-storage": "128Gi"}) == {
        **defaults,
        **configured,
    }
    # An operator who sets no disk cap gets no disk limit.
    assert _resource_limits({}, {}, caps) == defaults


@requires_opensandbox
@replaces_sdk_entry_points
@pytest.mark.parametrize(
    ("requested", "expected"),
    [
        ({}, {"cpu": "1", "memory": "2Gi", "ephemeral-storage": "20Gi"}),
        ({"cpu": 2}, {"cpu": "2000m", "memory": "2Gi", "ephemeral-storage": "20Gi"}),
        ({"memory_mib": 4096}, {"cpu": "1", "memory": "4096Mi", "ephemeral-storage": "20Gi"}),
        ({"disk_gib": 50}, {"cpu": "1", "memory": "2Gi", "ephemeral-storage": "50Gi"}),
    ],
)
async def test_a_capped_episode_always_gets_every_limit(
    monkeypatch: pytest.MonkeyPatch, requested: dict[str, int], expected: dict[str, str]
) -> None:
    # The SDK fills in its defaults only when `resource` is empty, so a partial map would drop a limit.
    from types import SimpleNamespace

    Sandbox = getattr(importlib.import_module("opensandbox"), "Sandbox")
    captured: dict[str, object] = {}

    async def capture_create(image: str, **kwargs: object) -> object:
        captured.update(kwargs)
        return SimpleNamespace(id="sandbox-1")

    monkeypatch.setattr(Sandbox, "create", staticmethod(capture_create))
    driver = OpenSandboxDriver(resource_caps={"cpu": "8.0", "memory": "32768Mi", "ephemeral-storage": "128Gi"})

    await driver.create(spec_with(**requested))

    assert captured["resource"] == expected


def test_default_limits_stay_within_the_caps():
    assert _resource_limits({}, {}, {"cpu": "0.5", "memory": "1024Mi"}) == {"cpu": "0.5", "memory": "1024Mi"}


def _api_error(status: int, code: str) -> Exception:
    exceptions = importlib.import_module("opensandbox.exceptions")
    return exceptions.SandboxApiException("boom", status_code=status, error=exceptions.SandboxError(code))


@requires_opensandbox
async def test_a_sandbox_the_server_no_longer_has_counts_as_closed() -> None:
    """The SDK resends a kill whose reply was lost, and the resend finds nothing left to kill."""
    sandbox = SimpleNamespace(destroy=AsyncMock(side_effect=_api_error(404, "KUBERNETES::SANDBOX_NOT_FOUND")))
    driver, handle = _driver_with_sandbox(sandbox)
    await driver.close(handle)


@requires_opensandbox
@pytest.mark.parametrize(("status", "code"), [(404, "UNEXPECTED_RESPONSE"), (500, "KUBERNETES::API_ERROR")])
async def test_the_backend_can_retry_a_failed_close(status: int, code: str) -> None:
    """A 404 from anything but the sandbox service, such as a proxy, does not show the sandbox is gone."""
    from sandboxed_gym.backends.opensandbox import OpenSandboxEpisodeBackend

    sandbox = SimpleNamespace(destroy=AsyncMock(side_effect=[_api_error(status, code), None]))
    backend = OpenSandboxEpisodeBackend(egress=build_egress_policy(EgressAllowlist()))
    backend._handles["sandbox-1"] = SandboxHandle(sandbox_id="sandbox-1", provider_name="opensandbox", raw=sandbox)

    with pytest.raises(Exception, match="boom"):
        await backend.close("sandbox-1")
    await backend.close("sandbox-1")
    await backend.close("sandbox-1")
    assert sandbox.destroy.await_count == 2
