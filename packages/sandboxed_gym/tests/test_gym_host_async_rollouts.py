# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""The Gym host's async rollout API: ``/rollouts/submit`` and ``/rollouts/results``.

The point of the API is that every request is safe to send again. A resend under the same request id must
never start a second batch, and a result must stay on the host until the caller acknowledges it, so a dropped
connection costs a retry rather than finished work.
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import http.client
import json
import socket
import threading
import time
from collections.abc import Iterator
from http.server import ThreadingHTTPServer
from typing import Any
from unittest.mock import MagicMock

import pytest
from sandboxed_gym.runtime import gym_host_runtime as runtime
from sandboxed_gym.runtime.agent_bundle import AGENT_BUNDLE_FEATURE


class _GatedHelper:
    """A rollout helper whose rollouts finish only when the test opens the gate, and that counts its batches."""

    def __init__(self) -> None:
        self.gate = threading.Event()
        self.batches: list[list[dict]] = []

    def run_examples(self, examples: list[dict], head_server_config: Any = None) -> Iterator[Any]:
        self.batches.append(examples)
        gate = self.gate

        async def one(row: dict) -> tuple[dict, dict]:
            while not gate.is_set():
                await asyncio.sleep(0.01)
            return row, {"reward": 1.0, "id": row.get("id")}

        return (one(row) for row in examples)


@pytest.fixture
def helper() -> _GatedHelper:
    return _GatedHelper()


@pytest.fixture
def host(helper: _GatedHelper, monkeypatch: pytest.MonkeyPatch) -> Iterator[str]:
    monkeypatch.setattr(runtime, "_READY", True)
    monkeypatch.setattr(runtime, "_HEAD_SERVER_CONFIG", MagicMock())
    monkeypatch.setattr(runtime, "_ROLLOUT_HELPER", helper)
    monkeypatch.setattr(runtime, "_ASYNC_ROLLOUTS", runtime.AsyncRollouts(max_entries=4))
    monkeypatch.setattr(runtime.Handler, "max_request_bytes", 4096)
    monkeypatch.setattr(runtime.Handler, "max_response_bytes", 65536)
    monkeypatch.setattr(runtime.Handler, "rollout_deadline_s", runtime._DEFAULT_ROLLOUT_DEADLINE_S)
    # Threaded, as in main(): a results call waits on the host, and another request must get through meanwhile.
    server = ThreadingHTTPServer(("127.0.0.1", 0), runtime.Handler)
    server.daemon_threads = True
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        yield f"127.0.0.1:{server.server_address[1]}"
    finally:
        helper.gate.set()
        server.shutdown()
        server.server_close()


def _post(conn: http.client.HTTPConnection, path: str, payload: Any) -> tuple[int, dict[str, Any], str | None]:
    conn.request("POST", path, body=json.dumps(payload).encode(), headers={"Content-Type": "application/json"})
    response = conn.getresponse()
    return response.status, json.loads(response.read().decode()), response.getheader("Connection")


def _call(host: str, path: str, payload: Any) -> tuple[int, dict[str, Any]]:
    conn = http.client.HTTPConnection(host, timeout=10)
    try:
        status, body, _ = _post(conn, path, payload)
        return status, body
    finally:
        conn.close()


def _submit(host: str, request_id: str, examples: list[dict]) -> tuple[int, dict[str, Any]]:
    return _call(host, "/rollouts/submit", {"request_id": request_id, "examples": examples})


def _results(host: str, ids: list[str], ack: list[str] | None = None, wait_s: float = 0) -> dict[str, Any]:
    status, body = _call(host, "/rollouts/results", {"ids": ids, "ack": ack or [], "wait_s": wait_s})
    assert status == 200, body
    return body


def test_health_advertises_the_async_api(host: str) -> None:
    conn = http.client.HTTPConnection(host, timeout=5)
    conn.request("GET", "/health")
    body = json.loads(conn.getresponse().read().decode())
    assert body["features"] == [AGENT_BUNDLE_FEATURE, runtime.ASYNC_ROLLOUTS_FEATURE]


def test_a_submitted_batch_is_collected_once_it_finishes(host: str, helper: _GatedHelper) -> None:
    assert _submit(host, "r1", [{"id": 1}, {"id": 2}]) == (202, {"request_id": "r1", "state": "running"})
    running = _results(host, ["r1"])
    assert running == {"results": [], "running": ["r1"], "unknown": []}

    helper.gate.set()
    done = _results(host, ["r1"], wait_s=5)
    assert [item["request_id"] for item in done["results"]] == ["r1"]
    assert [row["reward"] for row in done["results"][0]["response"]["results"]] == [1.0, 1.0]


def test_resending_the_same_submission_does_not_run_the_batch_again(host: str, helper: _GatedHelper) -> None:
    """The case the API exists for: the first submit's answer was lost, so the caller sends it again."""
    examples = [{"id": 1}]
    assert _submit(host, "r1", examples)[0] == 202
    assert _submit(host, "r1", examples) == (202, {"request_id": "r1", "state": "running"})
    helper.gate.set()
    _results(host, ["r1"], wait_s=5)
    assert _submit(host, "r1", examples) == (202, {"request_id": "r1", "state": "done"})
    assert len(helper.batches) == 1


def test_reusing_an_id_for_a_different_batch_is_refused(host: str, helper: _GatedHelper) -> None:
    assert _submit(host, "r1", [{"id": 1}])[0] == 202
    status, body = _submit(host, "r1", [{"id": 2}])
    assert status == 409
    assert body["error"]["code"] == "request_id_conflict"
    assert len(helper.batches) == 1


def test_a_result_stays_until_it_is_acknowledged(host: str, helper: _GatedHelper) -> None:
    """A results answer lost on the way back must not lose the result: asking again returns it again."""
    helper.gate.set()
    _submit(host, "r1", [{"id": 1}])
    first = _results(host, ["r1"], wait_s=5)
    again = _results(host, ["r1"])
    assert first["results"] == again["results"] != []

    after_ack = _results(host, ["r1"], ack=["r1"])
    assert after_ack == {"results": [], "running": [], "unknown": ["r1"]}
    # Acknowledging twice is harmless, so the acknowledgement can be resent too.
    assert _results(host, [], ack=["r1"]) == {"results": [], "running": [], "unknown": []}


def test_a_results_call_returns_as_soon_as_the_batch_finishes(host: str, helper: _GatedHelper) -> None:
    _submit(host, "r1", [{"id": 1}])
    threading.Timer(0.3, helper.gate.set).start()
    started = time.monotonic()
    body = _results(host, ["r1"], wait_s=10)
    assert body["results"] and time.monotonic() - started < 5


def test_a_results_wait_is_capped(host: str, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(runtime, "MAX_RESULTS_WAIT_S", 0.2)
    _submit(host, "r1", [{"id": 1}])
    started = time.monotonic()
    assert _results(host, ["r1"], wait_s=3600)["running"] == ["r1"]
    assert time.monotonic() - started < 5


def test_submissions_beyond_the_pending_limit_are_refused_not_evicted(host: str, helper: _GatedHelper) -> None:
    """Dropping an unacknowledged result would lose finished work silently, so a full host says no instead."""
    for index in range(4):
        assert _submit(host, f"r{index}", [{"id": index}])[0] == 202
    status, body = _submit(host, "r4", [{"id": 4}])
    assert status == 429
    assert body["error"]["code"] == "too_many_pending_rollouts"

    helper.gate.set()
    _results(host, ["r0"], ack=[], wait_s=5)
    _results(host, [], ack=["r0"])
    assert _submit(host, "r4", [{"id": 4}])[0] == 202


def test_a_batch_past_the_host_deadline_is_reported_and_abandoned(host: str, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(runtime.Handler, "rollout_deadline_s", 0.2)
    _submit(host, "r1", [{"id": 1}])
    started = time.monotonic()
    body = _results(host, ["r1"], wait_s=30)
    assert body["results"][0]["response"]["error"]["code"] == "deadline_exceeded"
    # Reported when the deadline passes, not when the wait runs out.
    assert time.monotonic() - started < 5


def test_a_failed_batch_reports_the_error_as_its_result(
    host: str, helper: _GatedHelper, monkeypatch: pytest.MonkeyPatch
) -> None:
    def broken(examples: list[dict], head_server_config: Any = None) -> Iterator[Any]:
        raise RuntimeError("environment exploded")

    monkeypatch.setattr(helper, "run_examples", broken)
    _submit(host, "r1", [{"id": 1}])
    error = _results(host, ["r1"], wait_s=5)["results"][0]["response"]["error"]
    assert error["code"] == "internal"
    assert "environment exploded" in error["message"]


@pytest.mark.parametrize(
    "payload",
    [
        {"request_id": "", "examples": []},
        {"request_id": "../x", "examples": []},
        {"request_id": "x" * 129, "examples": []},
        {"request_id": "r1", "examples": {"not": "a list"}},
        ["not", "an", "object"],
    ],
)
def test_a_malformed_submission_is_refused_before_anything_runs(host: str, helper: _GatedHelper, payload: Any) -> None:
    status, body = _call(host, "/rollouts/submit", payload)
    assert status == 400
    assert body["error"]["code"] == "internal"
    assert helper.batches == []


def test_the_short_requests_keep_their_connection_open(host: str, helper: _GatedHelper) -> None:
    """Several requests on one connection: what lets a caller pool connections through a slow-to-open route."""
    conn = http.client.HTTPConnection(host, timeout=10)
    try:
        status, _, connection = _post(conn, "/rollouts/submit", {"request_id": "r1", "examples": [{"id": 1}]})
        assert (status, connection) == (202, None)
        helper.gate.set()
        status, body, connection = _post(conn, "/rollouts/results", {"ids": ["r1"], "wait_s": 5})
        assert (status, connection) == (200, None)
        assert body["results"]
        status, _, _ = _post(conn, "/rollouts/results", {"ack": ["r1"]})
        assert status == 200
    finally:
        conn.close()


def test_rollouts_run_still_closes_its_connection(host: str, helper: _GatedHelper) -> None:
    helper.gate.set()
    conn = http.client.HTTPConnection(host, timeout=10)
    try:
        conn.request("POST", "/rollouts/run", body=json.dumps({"examples": [{"id": 1}]}).encode())
        response = conn.getresponse()
        response.read()
        assert response.getheader("Connection") == "close"
    finally:
        conn.close()


def test_a_refused_body_closes_the_connection(host: str) -> None:
    """A body left unread would be parsed as the next request, so a refusal before reading it must close."""
    conn = http.client.HTTPConnection(host, timeout=10)
    try:
        conn.request("POST", "/rollouts/submit", body=b"x" * 8192, headers={"Content-Type": "application/json"})
        response = conn.getresponse()
        response.read()
        assert response.status == 413
        assert response.getheader("Connection") == "close"
    finally:
        conn.close()


def test_a_cancelled_entry_reports_an_error_rather_than_raising() -> None:
    rollouts = runtime.AsyncRollouts(max_entries=2)
    future: concurrent.futures.Future[list[dict]] = concurrent.futures.Future()
    assert rollouts.submit("r1", "d", lambda: future)[0] == 202
    future.cancel()
    found = rollouts.results(["r1"], [], 0, deadline_s=60, max_response_bytes=4096)
    ((request_id, body),) = found["results"]
    assert request_id == "r1"
    assert json.loads(body)["error"]["code"] == "internal"


def test_results_larger_than_one_response_are_left_for_the_next_call() -> None:
    rollouts = runtime.AsyncRollouts(max_entries=4)
    for request_id in ("a", "b"):
        future: concurrent.futures.Future[list[dict]] = concurrent.futures.Future()
        future.set_result([{"blob": "x" * 300}])
        rollouts.submit(request_id, request_id, lambda future=future: future)
    found = rollouts.results(["a", "b"], [], 0, deadline_s=60, max_response_bytes=600)
    assert [request_id for request_id, _ in found["results"]] == ["a"]
    assert found["running"] == ["b"]


def test_a_results_call_for_unknown_ids_answers_at_once(host: str) -> None:
    """A host that restarted has nothing to wait for, so it says so without holding the caller for the wait."""
    started = time.monotonic()
    assert _results(host, ["gone"], wait_s=30) == {"results": [], "running": [], "unknown": ["gone"]}
    assert time.monotonic() - started < 5


def _raw(host: str, request: bytes) -> bytes:
    hostname, port = host.split(":")
    with socket.create_connection((hostname, int(port)), timeout=10) as sock:
        sock.sendall(request)
        received = b""
        while chunk := sock.recv(65536):
            received += chunk
    return received


@pytest.mark.parametrize(
    ("headers", "status"),
    [
        (b"Transfer-Encoding: chunked\r\n", b" 411 "),
        (b"Content-Length: -1\r\n", b" 400 "),
    ],
)
def test_a_body_the_host_cannot_read_closes_the_connection(host: str, headers: bytes, status: bytes) -> None:
    """Otherwise the unread body would be parsed as the next request, or the read would wait for the close."""
    received = _raw(
        host,
        b"POST /rollouts/results HTTP/1.1\r\nHost: x\r\n" + headers + b"\r\n" + b'5\r\n{"a":\r\n0\r\n\r\n',
    )
    # recv() returning b"" above means the host closed the connection after one response.
    assert received.count(b"HTTP/1.1 ") == 1
    assert status in received.split(b"\r\n", 1)[0]


def test_a_nan_wait_is_refused(host: str) -> None:
    status, body = _call(host, "/rollouts/results", json.loads('{"ids": [], "wait_s": NaN}'))
    assert status == 400


def test_a_malformed_request_line_is_answered_not_crashed(host: str) -> None:
    assert b" 400 " in _raw(host, b"GARBAGE\r\n\r\n").split(b"\r\n", 1)[0]
