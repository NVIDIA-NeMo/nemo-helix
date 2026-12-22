# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Run with the host's Gym installation against the real broker HTTP application."""

import asyncio
import json

import httpx
import pytest
from sandboxed_gym.backends.memory import InMemoryEpisodeBackend
from sandboxed_gym.config import EpisodeBrokerConfig
from sandboxed_gym.egress import build_egress_policy
from sandboxed_gym.http_app import build_broker_app
from sandboxed_gym.wire import BROKER_TOKEN_ENV, BROKER_URL_ENV

gym = pytest.importorskip("nemo_gym.sandbox")


@pytest.fixture
def broker(monkeypatch):
    from sandboxed_gym.runtime import broker_provider

    config = EpisodeBrokerConfig(
        job_id="pilot",
        backend="memory",
        allow_insecure_memory_backend=True,
        approved_images=("task:1",),
        max_ttl_s=9000,
        max_exec_timeout_s=5490,
        reject_excess_timeouts=True,
    )
    backend = InMemoryEpisodeBackend(build_egress_policy(config.egress_allowlist))
    app = build_broker_app(backend=backend, config=config, token="test-token")
    monkeypatch.setenv(BROKER_URL_ENV, "http://broker")
    monkeypatch.setenv(BROKER_TOKEN_ENV, "test-token")
    monkeypatch.setattr(broker_provider, "_transport", lambda: httpx.ASGITransport(app=app))
    return broker_provider.HelixBrokerProvider, backend


async def test_borrow_exec_transfer_and_close_over_broker(broker, tmp_path, monkeypatch):
    provider, backend = broker
    specs, commands = [], []
    create, execute = backend.create, backend.exec

    async def record_create(spec):
        specs.append(spec)
        return await create(spec)

    async def record_exec(backend_id, command, **kwargs):
        commands.append(kwargs["timeout_s"])
        return await execute(backend_id, command, **kwargs)

    monkeypatch.setattr(backend, "create", record_create)
    monkeypatch.setattr(backend, "exec", record_exec)
    owner = gym.AsyncSandbox(provider())
    await owner.start(
        gym.SandboxSpec(
            image="task:1", ttl_s=9000, ready_timeout_s=210, resources={"cpu": 2, "memory_mib": 8192}, workdir="/repo"
        )
    )
    assert len(specs) == 1 and specs[0].resources.cpu == 2 and specs[0].resources.memory_mib == 8192
    assert specs[0].ready_timeout_s == 210 and specs[0].ttl_s == 9000
    descriptor = json.loads(json.dumps(await owner.serialize(scope="operate")))
    assert descriptor["sandbox_id"] == owner.sandbox_id
    assert descriptor["sandbox_id"].startswith("ep_")
    assert "test-token" not in str(descriptor) and "http:" not in str(descriptor)
    guest = await gym.AsyncSandbox.connect(descriptor, provider=provider())
    assert await guest.status() == gym.SandboxStatus.RUNNING
    assert (await guest.exec("true", timeout_s=5490)).return_code == 0
    assert (await guest.exec("true", timeout_s=1890)).return_code == 0
    assert commands == [5490, 1890]
    source = tmp_path / "file"
    source.write_bytes(b"\x00\xff")
    await guest.upload(source, "/repo/file")
    copy = tmp_path / "copy"
    await guest.download("/repo/file", copy)
    assert copy.read_bytes() == source.read_bytes()
    await guest.disconnect()
    assert await owner.status() == gym.SandboxStatus.RUNNING
    await owner.stop()
    assert not await backend.list_backend_ids("pilot")


@pytest.mark.parametrize("problem", ["missing", "invalid", "protocol", "options"])
async def test_broker_validation_precedes_create(broker, monkeypatch, problem):
    from sandboxed_gym.runtime import broker_provider

    provider, backend = broker
    if problem == "missing":
        monkeypatch.delenv(BROKER_URL_ENV)
        with pytest.raises(RuntimeError):
            provider()
        return
    if problem == "invalid":
        monkeypatch.setenv(BROKER_TOKEN_ENV, "invalid")
    if problem == "protocol":
        monkeypatch.setattr(broker_provider, "BROKER_PROTOCOL_VERSION", "unknown")
    options = {"network_policy": {"defaultAction": "allow"}} if problem == "options" else {}
    client = provider()
    with pytest.raises((ValueError, RuntimeError, httpx.HTTPStatusError)):
        await client.create(gym.SandboxSpec(image="task:1", provider_options=options))
    await client.aclose()
    assert not await backend.list_backend_ids("pilot")


async def test_cancelled_exec_is_not_replayed_and_owner_can_close(broker, monkeypatch):
    provider, backend = broker
    entered = asyncio.Event()
    attempts = []

    async def wait_for_cancel(*args, **kwargs):
        attempts.append(1)
        entered.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(backend, "exec", wait_for_cancel)
    owner = gym.AsyncSandbox(provider())
    await owner.start(gym.SandboxSpec(image="task:1"))
    pending = asyncio.create_task(owner.exec("true"))
    await asyncio.wait_for(entered.wait(), timeout=3)
    pending.cancel()
    with pytest.raises(asyncio.CancelledError):
        await pending
    await owner.stop()
    assert attempts == [1] and not await backend.list_backend_ids("pilot")


async def test_gym_stages_each_startup_file_once(broker, monkeypatch):
    provider, backend = broker
    writes = []
    upload = backend.upload_file

    async def record_upload(backend_id, path, content):
        writes.append((path, content))
        return await upload(backend_id, path, content)

    monkeypatch.setattr(backend, "upload_file", record_upload)
    owner = gym.AsyncSandbox(provider())
    # Each file fits the broker's 32 MiB request cap, but the two together would not.
    large = bytes(16 * 2**20)
    await owner.start(gym.SandboxSpec(image="task:1", files={"/repo/a": large, "/repo/b": large, "/repo/c": "text"}))
    await owner.stop()
    assert [path for path, _ in writes] == ["/repo/a", "/repo/b", "/repo/c"]
    assert writes[0][1] == writes[1][1] == large and writes[2][1] == b"text"


async def test_an_invalid_startup_path_is_refused_before_create(broker, monkeypatch):
    provider, backend = broker
    creates = []

    async def record_create(spec):
        creates.append(spec)
        raise AssertionError("the broker created a sandbox")

    monkeypatch.setattr(backend, "create", record_create)
    with pytest.raises(ValueError, match="absolute"):
        await gym.AsyncSandbox(provider()).start(gym.SandboxSpec(image="task:1", files={"repo/a": b""}))
    assert creates == []


async def test_stop_is_confirmed_after_the_first_reply_is_lost(broker, monkeypatch):
    from sandboxed_gym.runtime import broker_provider

    provider, backend = broker
    app = broker_provider._transport()
    replies = []

    class LoseFirstDelete(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request):
            response = await app.handle_async_request(request)
            if request.method == "DELETE":
                replies.append(response.status_code)
                if len(replies) == 1:
                    raise httpx.ReadTimeout("reply lost", request=request)
            return response

    monkeypatch.setattr(broker_provider, "_transport", LoseFirstDelete)
    owner = gym.AsyncSandbox(provider())
    await owner.start(gym.SandboxSpec(image="task:1"))
    with pytest.raises(httpx.ReadTimeout):
        await owner.stop()
    await owner.stop()
    assert replies == [200, 200]
    assert not await backend.list_backend_ids("pilot")


@pytest.mark.parametrize("phase", ["agent", "verifier"])
async def test_pinned_deepswe_separates_provider_options_from_role_policy(broker, phase):
    from resources_servers.deepswe.app import DeepSWEResourcesServer, DeepSWEResourcesServerConfig

    provider, backend = broker
    config = DeepSWEResourcesServerConfig(
        host="127.0.0.1",
        port=9001,
        entrypoint="app.py",
        name="deepswe",
        tasks_dir="/job/environment/tasks",
        domain="coding",
        sandbox_provider="sandbox",
        sandbox_config={},
        enforce_agent_no_network=False,
    )

    # Use the pinned methods without the server constructor's private task store.
    class Options:
        _model_egress_target = DeepSWEResourcesServer._model_egress_target
        _provider_options = DeepSWEResourcesServer._provider_options

        def __init__(self, cfg):
            self.config = cfg

    options = Options(config)._provider_options(phase=phase)
    assert options == {}
    owner = gym.AsyncSandbox(provider())
    await owner.start(
        gym.SandboxSpec(image="task:1", resources={"cpu": 2, "memory_mib": 8192}, provider_options=options)
    )
    await owner.stop()
    assert not await backend.list_backend_ids("pilot")


@pytest.mark.parametrize("live", [True, False])
async def test_only_live_runtime_uses_bounded_puts(broker, tmp_path, monkeypatch, live):
    from sandboxed_gym.runtime import codex_runtime

    provider, backend = broker
    monkeypatch.setattr(codex_runtime, "PART_BYTES", 4)
    if live:
        monkeypatch.setenv("DEEPSWE_CODEX_RUNTIME", "/job/work/runtime")
    else:
        monkeypatch.delenv("DEEPSWE_CODEX_RUNTIME", raising=False)
    uploads = []

    async def observe(backend_id, path, content):
        uploads.append((path, content))

    monkeypatch.setattr(backend, "upload_file", observe)
    owner = gym.AsyncSandbox(provider())
    await owner.start(gym.SandboxSpec(image="task:1", resources={"cpu": 2}))
    source = tmp_path / "runtime.tar.gz"
    source.write_bytes(b"abcdef")
    target = "/tmp/nemo-gym-deepswe/.runtime-" + "b" * 32
    try:
        await owner.upload(source, target)
        await owner.upload(source, "/repo/runtime.tar.gz")
    finally:
        await owner.stop()
    expected = [(target + ".parts/0", b"abcd"), (target + ".parts/4", b"ef")] if live else [(target, b"abcdef")]
    assert uploads == [*expected, ("/repo/runtime.tar.gz", b"abcdef")]
