# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""The orchestrator's async rollout protocol, against the real Gym host handler.

What matters is what happens when a request is lost: the chunk must still return its results, and the host
must still run the batch exactly once.
"""

from __future__ import annotations

import asyncio
import http.client
import io
import json
import threading
import time
import urllib.error
from collections.abc import Iterator
from email.message import Message
from http.server import ThreadingHTTPServer
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

import pytest
import sandboxed_gym.host.models as host_models
from sandboxed_gym import orchestrator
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


def test_lost_results_answers_are_asked_again_without_submitting_again(
    rollout_url: str, helper: _Helper, monkeypatch: pytest.MonkeyPatch
) -> None:
    """More lost results answers in a row than rollout_max_attempts: still only results is asked again."""
    calls = _fail_first(monkeypatch, "/rollouts/results", times=5)
    results = run_coro_sync(_session(rollout_url, rollout_max_attempts=3).arun_rollouts([{"id": 1}]))
    assert [row["id"] for row in results] == [1]
    assert len(helper.batches) == 1
    assert sum(1 for url in calls if url.endswith("/rollouts/submit")) == 1


def test_a_host_that_restarts_during_lost_results_runs_the_batch_once(
    rollout_url: str, helper: _Helper, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The host restarts while results answers are lost. Asking again reports the loss; submitting again would
    have run the chunk a second time on the new host's empty registry."""
    original = SandboxedGymSession._async_call
    lost = 0

    def call(self: SandboxedGymSession, url: str, body: bytes, **kwargs: Any) -> bytes:
        nonlocal lost
        answer = original(self, url, body, **kwargs)
        if url.endswith("/rollouts/results") and lost < 3:
            lost += 1
            if lost == 3:
                runtime._ASYNC_ROLLOUTS._entries.clear()
            raise RolloutTransportError(f"{url} lost its answer", retryable=True, origin="proxy")
        return answer

    monkeypatch.setattr(SandboxedGymSession, "_async_call", call)
    with pytest.raises(RolloutTransportError, match="no record"):
        run_coro_sync(_session(rollout_url, rollout_max_attempts=3).arun_rollouts([{"id": 1}]))
    assert len(helper.batches) == 1


def test_a_retried_chunk_keeps_its_place_in_rollout_max_in_flight(
    rollout_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A lost submit answer leaves the batch running on the host, so the chunk keeps its slot while it retries."""
    active, most = 0, 0

    class _Slow(_Helper):
        def run_examples(self, examples: list[dict], head_server_config: Any = None) -> Iterator[Any]:
            async def one(row: dict) -> tuple[dict, dict]:
                nonlocal active, most
                active += 1
                most = max(most, active)
                await asyncio.sleep(0.2)
                active -= 1
                return row, {"reward": 1.0, "id": row.get("id")}

            return (one(row) for row in examples)

    monkeypatch.setattr(runtime, "_ROLLOUT_HELPER", _Slow())
    _fail_first(monkeypatch, "/rollouts/submit", times=1)
    session = _session(rollout_url, rollout_chunk_size=1, rollout_max_in_flight=1)
    results = run_coro_sync(session.arun_rollouts([{"id": 1}, {"id": 2}]))
    assert sorted(row["id"] for row in results) == [1, 2]
    assert most == 1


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


@pytest.mark.parametrize("answer", [b'{"no": "results"}', b'{"results": null, "unknown": []}'])
def test_a_malformed_results_answer_is_a_contract_failure(monkeypatch: pytest.MonkeyPatch, answer: bytes) -> None:
    seen = _answers(monkeypatch, b'{"request_id": "r1", "state": "running"}', answer, b"{}")
    with pytest.raises(RolloutTransportError) as exc:
        run_coro_sync(_session("http://host/rollouts/run").arun_rollouts([{"id": 1}]))
    assert exc.value.retryable is False
    assert "not a results object" in str(exc.value)
    # The chunk failed for good, so its batch is still acknowledged and stops holding a slot on the host.
    assert [url.rsplit("/", 1)[1] for url in seen] == ["submit", "results", "results"]


class _CutOff(io.BytesIO):
    """An error body whose connection drops while it's being read."""

    def read(self, *args: Any) -> bytes:
        raise http.client.IncompleteRead(b"")


def test_a_cut_off_error_body_keeps_its_status(monkeypatch: pytest.MonkeyPatch) -> None:
    """A 429 whose body can't be read is still a full host, asked again, not a crash."""
    full = urllib.error.HTTPError("http://host/x", 429, "full", Message(), _CutOff())
    seen = _answers(monkeypatch, full, b'{"request_id": "r1", "state": "running"}', _done, b"{}")
    assert run_coro_sync(_session("http://host/rollouts/run").arun_rollouts([{"id": 1}])) == [{"id": 1}]
    assert [url.rsplit("/", 1)[1] for url in seen] == ["submit", "submit", "results", "results"]


def test_a_chunk_whose_submit_answers_are_all_lost_releases_its_batch(monkeypatch: pytest.MonkeyPatch) -> None:
    """The host may have accepted a submit whose answer never arrived, and nothing else would ever collect it."""
    lost = urllib.error.URLError("connection reset")
    acknowledged: list[list[str]] = []

    def _acknowledge(request: dict[str, Any]) -> bytes:
        acknowledged.append(request["ack"])
        return b"{}"

    seen = _answers(monkeypatch, lost, lost, _acknowledge)
    with pytest.raises(RolloutTransportError):
        run_coro_sync(_session("http://host/rollouts/run", rollout_max_attempts=2).arun_rollouts([{"id": 1}]))
    assert [url.rsplit("/", 1)[1] for url in seen] == ["submit", "submit", "results"]
    assert len(acknowledged) == 1 and len(acknowledged[0]) == 1


def test_a_lost_submit_answer_then_a_refusal_releases_its_batch(monkeypatch: pytest.MonkeyPatch) -> None:
    """The first submit may have started the batch even though the retry was refused."""
    acknowledged: list[list[str]] = []

    def _acknowledge(request: dict[str, Any]) -> bytes:
        acknowledged.append(request["ack"])
        return b"{}"

    seen = _answers(monkeypatch, urllib.error.URLError("connection reset"), _status(404, b"not found"), _acknowledge)
    with pytest.raises(RolloutTransportError):
        run_coro_sync(_session("http://host/rollouts/run", rollout_max_attempts=3).arun_rollouts([{"id": 1}]))
    assert [url.rsplit("/", 1)[1] for url in seen] == ["submit", "submit", "results"]
    assert len(acknowledged) == 1 and len(acknowledged[0]) == 1


def test_a_submit_the_host_refused_is_not_acknowledged(monkeypatch: pytest.MonkeyPatch) -> None:
    """A host without the API never accepted the batch, so there is nothing to release."""
    seen = _answers(monkeypatch, _status(404, b"not found"))
    with pytest.raises(RolloutTransportError):
        run_coro_sync(_session("http://host/rollouts/run").arun_rollouts([{"id": 1}]))
    assert [url.rsplit("/", 1)[1] for url in seen] == ["submit"]


def test_a_failed_release_does_not_replace_the_chunks_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    lost = urllib.error.URLError("connection reset")
    _answers(monkeypatch, lost, lost, urllib.error.URLError("still down"))
    with pytest.raises(RolloutTransportError, match="failed after 2 attempt"):
        run_coro_sync(_session("http://host/rollouts/run", rollout_max_attempts=2).arun_rollouts([{"id": 1}]))


def test_a_release_the_host_never_finishes_answering_is_given_up(
    rollout_url: str, helper: _Helper, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Every byte restarts the request's own timeout, so only a deadline on this side can end the release."""
    monkeypatch.setattr(orchestrator, "_RELEASE_TIMEOUT_S", 0.3, raising=False)
    stop = threading.Event()
    lost: list[str] = []
    handle = runtime.Handler.do_POST

    def do_post(handler: Any) -> None:
        body = handler.rfile.read(int(handler.headers["Content-Length"]))
        request = json.loads(body)
        handler.close_connection = True
        if handler.path.endswith("/submit") and request["examples"][0]["_ng_task_index"] == 0:
            lost.append(request["request_id"])
        elif lost and request.get("ack") == lost:
            handler.send_response(200)
            handler.send_header("Content-Length", "1000")
            handler.end_headers()
            for _ in range(100):
                if stop.wait(0.1):
                    return
                handler.wfile.write(b" ")
        else:
            handler.rfile = io.BytesIO(body)
            handle(handler)

    monkeypatch.setattr(runtime.Handler, "do_POST", do_post)
    session = _session(
        rollout_url,
        rollout_chunk_size=1,
        rollout_max_attempts=1,
        rollout_max_in_flight=2,
        rollout_admission_window_s=60,
    )
    before = set(threading.enumerate())
    started = time.monotonic()
    try:
        rows = run_coro_sync(session.arun_rollouts([{"_ng_task_index": 0}, {"_ng_task_index": 1}]))
        elapsed = time.monotonic() - started
        blocked = [thread for thread in threading.enumerate() if thread not in before]
    finally:
        stop.set()
    assert elapsed < 5
    assert {row["_ng_task_index"]: row.get("_ng_failure_class", row.get("reward")) for row in rows} == {
        0: "unconfirmed_collection",
        1: 1.0,
    }
    assert len(helper.batches) == 1
    # The process waits at exit for threads that are not daemons.
    assert blocked and all(thread.daemon for thread in blocked)


@pytest.mark.parametrize("route", ["/submit", "/results"])
def test_a_rollout_given_up_at_the_deadline_releases_its_batch(
    rollout_url: str, helper: _Helper, monkeypatch: pytest.MonkeyPatch, route: str
) -> None:
    """The host never drops a batch by itself, and a reply that keeps trickling never fails on its own."""
    monkeypatch.setattr(orchestrator, "_LOST_REPLY_GRACE_S", 0.2)
    stop = threading.Event()
    handle = runtime.Handler.do_POST

    def do_post(handler: Any) -> None:
        body = handler.rfile.read(int(handler.headers["Content-Length"]))
        handler.rfile = io.BytesIO(body)
        if stop.is_set() or not handler.path.endswith(route) or json.loads(body).get("ack"):
            handle(handler)
            return
        # The host handles the request; only its answer never finishes.
        wire, handler.wfile = handler.wfile, io.BytesIO()
        handle(handler)
        handler.wfile, handler.close_connection = wire, True
        handler.send_response(200)
        handler.send_header("Content-Length", "1000")
        handler.end_headers()
        while not stop.wait(0.05):
            handler.wfile.write(b" ")

    monkeypatch.setattr(runtime.Handler, "do_POST", do_post)
    session = _session(
        rollout_url,
        rollout_chunk_size=1,
        rollout_max_attempts=1,
        rollout_admission_window_s=60,
        rollout_timeout_s=0.5,
    )
    before = set(threading.enumerate())
    try:
        rows = run_coro_sync(session.arun_rollouts([{"_ng_task_index": 0}]))
        held = dict(runtime._ASYNC_ROLLOUTS._entries)
    finally:
        stop.set()
        # The abandoned request ends once the host answers it. Left running, it would reach the next test's host.
        abandoned = [t for t in threading.enumerate() if t not in before and t.name == "gym-rollout"]
        for thread in abandoned:
            thread.join(5)
    assert abandoned and not any(thread.is_alive() for thread in abandoned)
    assert [row["_ng_failure_class"] for row in rows] == ["unconfirmed_collection"]
    assert len(helper.batches) == 1
    assert held == {}


def test_more_chunks_in_flight_than_the_host_keeps_is_refused_up_front() -> None:
    with pytest.raises(ValueError, match="rollout_max_in_flight"):
        _session("http://host/rollouts/run", rollout_max_in_flight=runtime.DEFAULT_MAX_PENDING_ROLLOUTS + 1)


@pytest.mark.parametrize("protocol", ["sync", "async"])
def test_invalid_identity_fails_before_execution(
    rollout_url: str, helper: _Helper, monkeypatch: pytest.MonkeyPatch, protocol: str
) -> None:
    monkeypatch.setenv("NHX_GYM_RECORD_ROLLOUTS", "1")
    session = _session(rollout_url, rollout_protocol=protocol)
    # No task or rollout index. A recorded rollout must reject this before dispatch.
    examples = [{"id": 1}]
    with pytest.raises(runtime.InvalidRolloutEvidence, match="Host rejected rollout identity"):
        run_coro_sync(session.arun_rollouts(examples))
    assert helper.batches == []
    assert runtime._ASYNC_ROLLOUTS._entries == {}
