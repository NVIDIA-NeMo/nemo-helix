# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""The driver-side sweep that destroys a job's sandboxes on cancel or exit.

The actor's own teardown does not run when Ray kills that worker, which is what
a cancel does. These tests invoke the hooks directly: delivering a real signal
would take the session down with the handler's re-raise.
"""

from __future__ import annotations

import asyncio
import signal
import subprocess
import sys
import textwrap
from collections.abc import Callable, Mapping
from typing import Any

import pytest
import sandboxed_gym.job_reaper as job_reaper
import sandboxed_gym.orchestrator as orchestrator_module
from sandboxed_gym.config import JOB_ID_METADATA_KEY
from sandboxed_gym.job_reaper import create_in_flight, reap_job_sandboxes
from sandboxed_gym.orchestrator import (
    _INSTALLED,
    _TERMINATION_SHUTDOWNS,
    TERMINATION_SIGNALS,
    install_job_sandbox_reaper,
)


@pytest.fixture(autouse=True)
def restore_process_state(monkeypatch: pytest.MonkeyPatch):
    """Undo the process-global handlers, atexit hooks, and the once-per-job guard."""
    original = {signum: signal.getsignal(signum) for signum in TERMINATION_SIGNALS}
    # Tests replace signal.signal through the same monkeypatch, which is undone only after this
    # teardown, so restore the handlers with the real function.
    set_handler = signal.signal
    registered: list[Callable[..., object]] = []
    installed = set(_INSTALLED)
    prior_shutdowns = list(_TERMINATION_SHUTDOWNS)
    refused = set(job_reaper._REFUSED_JOBS)
    in_flight = dict(job_reaper._CREATES_IN_FLIGHT)
    _TERMINATION_SHUTDOWNS.clear()

    # Record the hooks instead of registering them, so the test process never runs them at exit.
    monkeypatch.setattr(orchestrator_module, "register_atexit", registered.append)
    try:
        yield registered
    finally:
        for signum, handler in original.items():
            set_handler(signum, handler)
        _INSTALLED.clear()
        _INSTALLED.update(installed)
        _TERMINATION_SHUTDOWNS.clear()
        _TERMINATION_SHUTDOWNS.extend(prior_shutdowns)
        job_reaper._REFUSED_JOBS.clear()
        job_reaper._REFUSED_JOBS.update(refused)
        job_reaper._CREATES_IN_FLIGHT.clear()
        job_reaper._CREATES_IN_FLIGHT.update(in_flight)


class _Driver:
    """A fake OpenSandbox driver that records the metadata it is asked to match."""

    def __init__(self, *, connection: Mapping[str, str] | None = None, **kwargs: object) -> None:
        self.connection = dict(connection or {})
        self.metadata: dict[str, str] = {}
        self.error: BaseException | None = None

    async def destroy_sandboxes_matching(self, metadata: Mapping[str, str]) -> tuple[str, ...]:
        """Hang long past any caller timeout."""
        self.metadata = dict(metadata)
        if self.error is not None:
            raise self.error
        return ("sbx-1", "sbx-2")


def test_reap_destroys_every_sandbox_labeled_with_the_job(monkeypatch: pytest.MonkeyPatch) -> None:
    """Cancel has no actor handle left. The sweep is by the job id on the BatchSandbox."""
    created: list[_Driver] = []

    def _build(*, connection: Mapping[str, str] | None = None, **kwargs: object) -> _Driver:
        driver = _Driver(connection=connection, **kwargs)
        created.append(driver)
        return driver

    monkeypatch.setattr("sandboxed_gym.backends._opensandbox_driver.OpenSandboxDriver", _build)

    removed = reap_job_sandboxes(
        "rl-e6b8b524a645",
        host_provider="opensandbox",
        host_provider_options={"connection": {"protocol": "http"}},
    )

    assert removed == ("sbx-1", "sbx-2")
    assert created[0].metadata == {JOB_ID_METADATA_KEY: "rl-e6b8b524a645"}
    assert created[0].connection["protocol"] == "http"
    assert created[0].connection["use_server_proxy"] is True


def test_reap_logs_a_control_plane_failure_and_returns(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """A sweep that raises must not turn process exit into a hung teardown."""

    def _build(*, connection: Mapping[str, str] | None = None, **kwargs: object) -> _Driver:
        driver = _Driver(connection=connection)
        driver.error = RuntimeError("opensandbox unreachable")
        return driver

    monkeypatch.setattr("sandboxed_gym.backends._opensandbox_driver.OpenSandboxDriver", _build)

    with caplog.at_level("ERROR"):
        assert reap_job_sandboxes("rl-1", host_provider="opensandbox") == ()

    assert "failed to reap sandboxes for job rl-1" in caplog.text


def test_reap_gives_up_after_the_callers_timeout(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """A caller inside a termination grace period bounds the sweep so its own teardown still runs."""

    class _Hung(_Driver):
        """A driver whose sweep never finishes."""

        async def destroy_sandboxes_matching(self, metadata: Mapping[str, str]) -> tuple[str, ...]:
            """Hang long past any caller timeout."""
            await asyncio.sleep(60)
            return ()

    monkeypatch.setattr(
        "sandboxed_gym.backends._opensandbox_driver.OpenSandboxDriver",
        lambda *, connection=None, **kwargs: _Hung(connection=connection),
    )

    with caplog.at_level("ERROR"):
        assert reap_job_sandboxes("rl-1", host_provider="opensandbox", timeout_s=0.05) == ()

    assert "failed to reap sandboxes for job rl-1" in caplog.text


def test_reap_logs_an_unknown_provider_and_returns(caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level("ERROR"):
        assert reap_job_sandboxes("rl-1", host_provider="no-such-provider") == ()

    assert "failed to reap sandboxes for job rl-1" in caplog.text


class _FakeHostProvider:
    def __init__(self) -> None:
        self.destroyed: list[str] = []

    async def destroy_job_sandboxes(self, job_id: str) -> tuple[str, ...]:
        await asyncio.sleep(0)
        self.destroyed.append(job_id)
        return ("gym-host-1",)


def test_reap_completes_when_called_inside_a_running_event_loop(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """A SIGINT to ``serve --mode orchestrator`` runs the reaper while Uvicorn's loop is running.

    ``asyncio.run`` refuses to nest there, so the destroy was never awaited and the Gym host
    container outlived the CLI.
    """
    provider = _FakeHostProvider()

    def _get(name: str, options: Mapping[str, Any] | None = None) -> _FakeHostProvider:
        return provider

    monkeypatch.setattr("sandboxed_gym.job_reaper.get_host_provider", _get)

    async def _as_uvicorn_would() -> tuple[str, ...]:
        return reap_job_sandboxes("rl-1", host_provider="docker")

    with caplog.at_level("ERROR"):
        removed = asyncio.run(_as_uvicorn_would())

    assert removed == ("gym-host-1",)
    assert provider.destroyed == ["rl-1"]
    assert "failed to reap" not in caplog.text


def test_reap_resolves_the_control_plane_from_a_real_atexit_hook() -> None:
    """Thread pools refuse work before atexit hooks run, and DNS resolution runs on the loop's pool.

    A subprocess, because only a real interpreter exit puts the pools in that state. The hook also
    refuses new threads, as CPython 3.12.0 does during atexit, so the reap must not start one.
    """
    script = textwrap.dedent(
        """
        import asyncio, atexit, threading
        import sandboxed_gym.job_reaper as job_reaper

        class _Provider:
            async def destroy_job_sandboxes(self, job_id):
                await asyncio.get_running_loop().getaddrinfo("localhost", 80)
                return ("gym-host-1",)

        def _refuse_threads(self):
            raise RuntimeError("can't create new thread at interpreter shutdown")

        def _reap_at_exit():
            threading.Thread.start = _refuse_threads
            print("removed", job_reaper.reap_job_sandboxes("rl-1", host_provider="opensandbox"))

        job_reaper.get_host_provider = lambda name, options=None: _Provider()
        atexit.register(_reap_at_exit)
        """
    )
    result = subprocess.run([sys.executable, "-c", script], capture_output=True, text=True, timeout=60, check=True)

    assert "removed ('gym-host-1',)" in result.stdout
    assert "failed to reap" not in result.stderr


def test_exit_and_cancel_both_reap(monkeypatch: pytest.MonkeyPatch, restore_process_state) -> None:
    """atexit covers a failed process. SIGTERM covers a cancel, which does not run atexit."""
    calls: list[str] = []
    monkeypatch.setattr(orchestrator_module, "kill", lambda pid, sig: calls.append(f"kill:{sig}"))
    monkeypatch.setattr(
        "sandboxed_gym.job_reaper.reap_job_sandboxes",
        lambda job_id, **kwargs: calls.append(job_id) or (),
    )

    install_job_sandbox_reaper(
        "rl-1",
        host_provider="opensandbox",
        host_provider_options={"connection": {"protocol": "http"}},
    )
    install_job_sandbox_reaper("rl-1", host_provider="opensandbox")

    assert restore_process_state, "nothing was registered with atexit"
    for hook in restore_process_state:
        hook()

    handler = signal.getsignal(signal.SIGTERM)
    assert not isinstance(handler, int) and handler is not None
    handler(signal.SIGTERM, None)

    assert calls == ["rl-1", "rl-1", "kill:15"]


class _ServerStillCreating:
    """A create whose sandbox the server makes only after the reap has started looking."""

    def __init__(self, *, appears_on_call: int, sandbox_id: str = "gym-host-late") -> None:
        self.calls = 0
        self._appears_on_call = appears_on_call
        self._sandbox_id = sandbox_id

    async def __call__(self) -> tuple[str, ...]:
        self.calls += 1
        return (self._sandbox_id,) if self.calls == self._appears_on_call else ()


@pytest.fixture
def fake_job_sweep(monkeypatch: pytest.MonkeyPatch) -> _FakeHostProvider:
    provider = _FakeHostProvider()
    monkeypatch.setattr("sandboxed_gym.job_reaper.get_host_provider", lambda name, options=None: provider)
    monkeypatch.setattr("sandboxed_gym.job_reaper.SETTLE_POLL_S", 0.01)
    return provider


def test_reap_destroys_a_sandbox_the_server_makes_after_the_sweep(fake_job_sweep: _FakeHostProvider) -> None:
    """A cancel can land while the create request is open and before OpenSandbox has made the BatchSandbox.

    The server makes it anyway, after the job's sweep found nothing, and it then runs until its TTL.
    """
    rollback = _ServerStillCreating(appears_on_call=3)

    with create_in_flight("eval-1", "attempt-1", rollback):
        removed = reap_job_sandboxes("eval-1", host_provider="opensandbox")

    assert removed == ("gym-host-late", "gym-host-1")
    assert rollback.calls == 3
    assert fake_job_sweep.destroyed == ["eval-1"]


def test_reap_leaves_another_jobs_create_alone(fake_job_sweep: _FakeHostProvider) -> None:
    rollback = _ServerStillCreating(appears_on_call=1)

    with create_in_flight("eval-2", "attempt-1", rollback), create_in_flight(None, "attempt-2", rollback):
        reap_job_sandboxes("eval-1", host_provider="opensandbox")

    assert rollback.calls == 0


def test_reap_stops_waiting_for_a_create_that_returned(fake_job_sweep: _FakeHostProvider) -> None:
    """A create that returned has a sandbox the job's sweep can name, so the reap stops polling for it."""
    rollback = _ServerStillCreating(appears_on_call=0)

    async def _returns_during_the_reap() -> tuple[str, ...]:
        context.__exit__(None, None, None)
        return await rollback()

    context = create_in_flight("eval-1", "attempt-1", _returns_during_the_reap)
    context.__enter__()

    assert reap_job_sandboxes("eval-1", host_provider="opensandbox", timeout_s=5) == ("gym-host-1",)
    assert rollback.calls == 1


def test_reap_still_sweeps_the_job_when_a_create_never_materializes(
    fake_job_sweep: _FakeHostProvider, caplog: pytest.LogCaptureFixture
) -> None:
    """Waiting on a create must not use up the time the job's own sweep needs."""
    rollback = _ServerStillCreating(appears_on_call=0)

    with caplog.at_level("WARNING"), create_in_flight("eval-1", "attempt-1", rollback):
        removed = reap_job_sandboxes("eval-1", host_provider="opensandbox", timeout_s=0.2)

    assert removed == ("gym-host-1",)
    assert rollback.calls > 1
    assert "still in flight" in caplog.text


def test_reap_keeps_polling_a_create_whose_rollback_failed(fake_job_sweep: _FakeHostProvider) -> None:
    calls = 0

    async def _flaky() -> tuple[str, ...]:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise RuntimeError("opensandbox hiccup")
        return ("gym-host-late",)

    with create_in_flight("eval-1", "attempt-1", _flaky):
        removed = reap_job_sandboxes("eval-1", host_provider="opensandbox")

    assert removed == ("gym-host-late", "gym-host-1")


def test_a_terminating_job_refuses_new_creates(restore_process_state) -> None:
    """A create that registered after the reap read the registry would send its request unseen and outlive the job."""
    rollback = _ServerStillCreating(appears_on_call=1)
    job_reaper.refuse_creates("eval-1")

    with pytest.raises(RuntimeError, match="eval-1"), create_in_flight("eval-1", "attempt-1", rollback):
        pass

    assert job_reaper._CREATES_IN_FLIGHT == {}
    with create_in_flight("eval-2", "attempt-2", rollback):
        assert "attempt-2" in job_reaper._CREATES_IN_FLIGHT


def test_the_termination_hook_refuses_creates_before_it_reaps(
    monkeypatch: pytest.MonkeyPatch, restore_process_state
) -> None:
    refused_during_reap: list[bool] = []

    def _reap(job_id: str, **kwargs: object) -> tuple[str, ...]:
        refused_during_reap.append(job_id in job_reaper._REFUSED_JOBS)
        return ()

    monkeypatch.setattr("sandboxed_gym.job_reaper.reap_job_sandboxes", _reap)
    install_job_sandbox_reaper("eval-1", host_provider="opensandbox")

    for hook in restore_process_state:
        hook()

    assert refused_during_reap == [True]


def test_a_create_that_fails_while_its_job_is_torn_down_is_still_reaped(fake_job_sweep: _FakeHostProvider) -> None:
    """A client-side create failure, such as a request timeout, does not stop the server making the sandbox."""
    rollback = _ServerStillCreating(appears_on_call=2)
    context = create_in_flight("eval-1", "attempt-1", rollback)
    context.__enter__()
    job_reaper.refuse_creates("eval-1")
    failure = TimeoutError("create request timed out")

    assert context.__exit__(TimeoutError, failure, None) is False

    assert reap_job_sandboxes("eval-1", host_provider="opensandbox") == ("gym-host-late", "gym-host-1")


def test_a_failed_create_of_a_live_job_leaves_the_registry() -> None:
    with pytest.raises(TimeoutError), create_in_flight("eval-1", "attempt-1", _ServerStillCreating(appears_on_call=1)):
        raise TimeoutError("create request timed out")

    assert job_reaper._CREATES_IN_FLIGHT == {}


def test_a_short_budget_still_leaves_the_sweep_its_share(monkeypatch: pytest.MonkeyPatch) -> None:
    """Waiting between polls must not run past the in-flight deadline into the time the sweep needs."""

    class _SlowSweep(_FakeHostProvider):
        async def destroy_job_sandboxes(self, job_id: str) -> tuple[str, ...]:
            await asyncio.sleep(0.1)
            return await super().destroy_job_sandboxes(job_id)

    provider = _SlowSweep()
    monkeypatch.setattr("sandboxed_gym.job_reaper.get_host_provider", lambda name, options=None: provider)

    with create_in_flight("eval-1", "attempt-1", _ServerStillCreating(appears_on_call=0)):
        removed = reap_job_sandboxes("eval-1", host_provider="opensandbox", timeout_s=0.4)

    assert removed == ("gym-host-1",)


def test_a_hung_rollback_does_not_starve_another_create(fake_job_sweep: _FakeHostProvider) -> None:
    async def _hangs() -> tuple[str, ...]:
        await asyncio.sleep(60)
        return ()

    with (
        create_in_flight("eval-1", "attempt-hung", _hangs),
        create_in_flight("eval-1", "attempt-late", _ServerStillCreating(appears_on_call=1)),
    ):
        removed = reap_job_sandboxes("eval-1", host_provider="opensandbox", timeout_s=1)

    assert removed == ("gym-host-late", "gym-host-1")


def test_a_hung_rollback_does_not_stop_another_create_being_polled_again(fake_job_sweep: _FakeHostProvider) -> None:
    async def _hangs() -> tuple[str, ...]:
        await asyncio.sleep(60)
        return ()

    with (
        create_in_flight("eval-1", "attempt-hung", _hangs),
        create_in_flight("eval-1", "attempt-late", _ServerStillCreating(appears_on_call=3)),
    ):
        removed = reap_job_sandboxes("eval-1", host_provider="opensandbox", timeout_s=1)

    assert removed == ("gym-host-late", "gym-host-1")
