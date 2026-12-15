# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""The orchestrator's async rollout protocol, against the real Gym host handler.

What matters is what happens when a request is lost: the chunk must still return its results, and the host
must still run the batch exactly once.
"""

from __future__ import annotations

import asyncio
import io
import json
import threading
import urllib.error
from collections.abc import Iterator
from email.message import Message
from http.server import ThreadingHTTPServer
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

import pytest
import sandboxed_gym.host.models as host_models
from sandboxed_gym.config import BrokerEndpoint
from sandboxed_gym.host.models import GymHostHandle
from sandboxed_gym.orchestrator import RolloutTransportError, SandboxedGymSession
from sandboxed_gym.run_sync import run_coro_sync
from sandboxed_gym.runtime import gym_host_runtime as runtime
from sandboxed_gym.serve_config import SandboxedGymServeConfig


class _Helper:
    """Finishes every rollout at once and counts the batches it was asked to run."""

    def __init__(self) -> None:
        self.batches: list[list[dict]] = []

    def run_examples(self, examples: list[dict], head_server_config: Any = None) -> Iterator[Any]:
        self.batches.append(examples)

        async def one(row: dict) -> tuple[dict, dict]:
            await asyncio.sleep(0.05)
            return row, {"reward": 1.0, "id": row.get("id")}

        return (one(row) for row in examples)


@pytest.fixture
def helper() -> _Helper:
    return _Helper()


@pytest.fixture
def rollout_url(helper: _Helper, monkeypatch: pytest.MonkeyPatch) -> Iterator[str]:
    monkeypatch.setattr(runtime, "_READY", True)
    monkeypatch.setattr(runtime, "_HEAD_SERVER_CONFIG", MagicMock())
    monkeypatch.setattr(runtime, "_ROLLOUT_HELPER", helper)
    monkeypatch.setattr(runtime, "_ASYNC_ROLLOUTS", runtime.AsyncRollouts())
    server = ThreadingHTTPServer(("127.0.0.1", 0), runtime.Handler)
    server.daemon_threads = True
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}/rollouts/run"
    finally:
        server.shutdown()
        server.server_close()


def _session(rollout_url: str, **sandbox_overrides: Any) -> SandboxedGymSession:
    cfg = SandboxedGymServeConfig.model_validate(
        {
            "job_id": "job-1",
            "sandbox": {
                "image": "runtime:dev",
                "network_policy": {"egress_allow": []},
                "environment_pvc_claim": "env",
                "workspace_pvc_claim": "work",
                "rollout_retry_backoff_s": 0,
                "rollout_protocol": "async",
                "rollout_results_wait_s": 2,
                **sandbox_overrides,
            },
        }
    )
    return SandboxedGymSession(
        cfg=cfg,
        broker_server=MagicMock(),
        broker=BrokerEndpoint(url="http://broker:1", host="broker", port=1, token="t"),
        host_provider=MagicMock(),
        host=GymHostHandle(host_id="h1", health_url="http://host/health", rollout_url=rollout_url, headers={}),
    )


def _fail_first(monkeypatch: pytest.MonkeyPatch, path: str, times: int) -> list[str]:
    """Make the first ``times`` calls to ``path`` fail in transit, after the host has handled them."""
    original = SandboxedGymSession._async_call
    calls: list[str] = []

    def call(self: SandboxedGymSession, url: str, body: bytes, **kwargs: Any) -> bytes:
        calls.append(url)
        answer = original(self, url, body, **kwargs)
        if url.endswith(path) and sum(1 for seen in calls if seen.endswith(path)) <= times:
            # The host did the work; only the answer is lost, which is the hard case.
            raise RolloutTransportError(f"{url} lost its answer", retryable=True, origin="proxy")
        return answer

    monkeypatch.setattr(SandboxedGymSession, "_async_call", call)
    return calls


def test_a_batch_runs_through_submit_and_results(rollout_url: str, helper: _Helper) -> None:
    session = _session(rollout_url, rollout_chunk_size=2)
    results = run_coro_sync(session.arun_rollouts([{"id": index} for index in range(5)]))
    assert sorted(row["id"] for row in results) == [0, 1, 2, 3, 4]
    assert len(helper.batches) == 3
    # Every result was acknowledged, so nothing is left holding memory on the host.
    assert runtime._ASYNC_ROLLOUTS._entries == {}


def test_a_lost_submit_answer_does_not_run_the_batch_twice(
    rollout_url: str, helper: _Helper, monkeypatch: pytest.MonkeyPatch
) -> None:
    _fail_first(monkeypatch, "/rollouts/submit", times=1)
    results = run_coro_sync(_session(rollout_url).arun_rollouts([{"id": 1}]))
    assert [row["id"] for row in results] == [1]
    assert len(helper.batches) == 1


def test_a_lost_results_answer_is_asked_again(
    rollout_url: str, helper: _Helper, monkeypatch: pytest.MonkeyPatch
) -> None:
    _fail_first(monkeypatch, "/rollouts/results", times=2)
    results = run_coro_sync(_session(rollout_url).arun_rollouts([{"id": 1}]))
    assert [row["id"] for row in results] == [1]
    assert len(helper.batches) == 1


def test_a_chunk_retried_from_the_start_picks_up_the_same_batch(
    rollout_url: str, helper: _Helper, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Enough lost results answers to fail one attempt: the retry submits under the same id."""
    calls = _fail_first(monkeypatch, "/rollouts/results", times=3)
    results = run_coro_sync(_session(rollout_url, rollout_max_attempts=3).arun_rollouts([{"id": 1}]))
    assert [row["id"] for row in results] == [1]
    assert len(helper.batches) == 1
    assert sum(1 for url in calls if url.endswith("/rollouts/submit")) == 2


def test_a_host_without_the_async_api_says_so(monkeypatch: pytest.MonkeyPatch) -> None:
    def refuse(request: Any, timeout: float) -> Any:
        raise urllib.error.HTTPError(request.full_url, 404, "not found", Message(), io.BytesIO(b""))

    monkeypatch.setattr(host_models, "build_opener", lambda *handlers: SimpleNamespace(open=refuse))
    with pytest.raises(RolloutTransportError) as exc:
        run_coro_sync(_session("http://host/rollouts/run").arun_rollouts([{"id": 1}]))
    assert exc.value.retryable is False
    assert "rollout_protocol" in str(exc.value)


def test_a_host_that_lost_the_batch_is_not_retried(rollout_url: str, monkeypatch: pytest.MonkeyPatch) -> None:
    """An unknown id after a submit means the host restarted: the work is gone, and resubmitting would hide it."""
    original = SandboxedGymSession._async_call

    def call(self: SandboxedGymSession, url: str, body: bytes, **kwargs: Any) -> bytes:
        answer = original(self, url, body, **kwargs)
        if url.endswith("/rollouts/submit"):
            runtime._ASYNC_ROLLOUTS._entries.clear()
        return answer

    monkeypatch.setattr(SandboxedGymSession, "_async_call", call)
    with pytest.raises(RolloutTransportError) as exc:
        run_coro_sync(_session(rollout_url).arun_rollouts([{"id": 1}]))
    assert exc.value.retryable is False
    assert "no record" in str(exc.value)


def test_the_async_urls_keep_a_proxy_prefix() -> None:
    session = _session("https://proxy/sandboxes/abc/port/8080/rollouts/run")
    assert session._async_urls() == (
        "https://proxy/sandboxes/abc/port/8080/rollouts/submit",
        "https://proxy/sandboxes/abc/port/8080/rollouts/results",
    )


def test_sync_stays_the_default() -> None:
    cfg = SandboxedGymServeConfig.model_validate(
        {
            "job_id": "job-1",
            "sandbox": {
                "image": "runtime:dev",
                "network_policy": {"egress_allow": []},
                "environment_pvc_claim": "env",
                "workspace_pvc_claim": "work",
            },
        }
    )
    assert cfg.sandbox.rollout_protocol == "sync"


def _answers(monkeypatch: pytest.MonkeyPatch, *steps: Any) -> list[str]:
    """Answer successive host requests with ``steps``: an exception to raise, bytes to return, or a function of
    the request's JSON body that returns the bytes."""
    queue, seen = list(steps), []

    def open_fn(request: Any, timeout: float) -> Any:
        seen.append(request.full_url)
        step = queue.pop(0)
        if isinstance(step, BaseException):
            raise step
        if callable(step):
            step = step(json.loads(request.data))
        return io.BytesIO(step)

    monkeypatch.setattr(host_models, "build_opener", lambda *handlers: SimpleNamespace(open=open_fn))
    return seen


def _status(status: int, body: bytes) -> urllib.error.HTTPError:
    return urllib.error.HTTPError("http://host/x", status, "err", Message(), io.BytesIO(body))


def _done(request: dict[str, Any]) -> bytes:
    """A results answer reporting the polled batch as finished with one result."""
    (request_id,) = request["ids"]
    return json.dumps(
        {"results": [{"request_id": request_id, "response": {"results": [{"id": 1}]}}], "running": [], "unknown": []}
    ).encode()


def test_a_host_that_failed_to_start_is_not_retried(monkeypatch: pytest.MonkeyPatch) -> None:
    """The host's own 503 is a failed bootstrap: it will not pass, so retrying only delays the failure."""
    seen = _answers(monkeypatch, _status(503, b'{"error": {"code": "bootstrap_failed", "message": "boom"}}'))
    with pytest.raises(RolloutTransportError) as exc:
        run_coro_sync(_session("http://host/rollouts/run").arun_rollouts([{"id": 1}]))
    assert exc.value.retryable is False
    assert len(seen) == 1


def test_a_full_host_is_asked_again(monkeypatch: pytest.MonkeyPatch) -> None:
    seen = _answers(
        monkeypatch,
        _status(429, b'{"error": {"code": "too_many_pending_rollouts", "message": "full"}}'),
        b'{"request_id": "r1", "state": "running"}',
        _done,
        b'{"results": [], "running": [], "unknown": []}',
    )
    assert run_coro_sync(_session("http://host/rollouts/run").arun_rollouts([{"id": 1}])) == [{"id": 1}]
    assert [url.rsplit("/", 1)[1] for url in seen] == ["submit", "submit", "results", "results"]


def test_a_malformed_results_answer_is_a_contract_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    _answers(monkeypatch, b'{"request_id": "r1", "state": "running"}', b'{"no": "results"}')
    with pytest.raises(RolloutTransportError) as exc:
        run_coro_sync(_session("http://host/rollouts/run").arun_rollouts([{"id": 1}]))
    assert exc.value.retryable is False
    assert "not a results object" in str(exc.value)


def test_more_chunks_in_flight_than_the_host_keeps_is_refused_up_front() -> None:
    with pytest.raises(ValueError, match="rollout_max_in_flight"):
        _session("http://host/rollouts/run", rollout_max_in_flight=runtime.DEFAULT_MAX_PENDING_ROLLOUTS + 1)
