# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""How a rollout batch reaches the Gym host and how its failures are classified.

Two hops can refuse a rollout and they say so differently: the Gym host wraps its own failures as
a nested ``{"error": {...}}``, while the sandbox proxy answers with a flat ``{"code", "message"}``
-- and does so when its read timeout fires, where the message is empty. Confusing the two turns a
proxy giving up into "the environment failed", which sends the reader to the wrong system.
"""

from __future__ import annotations

import asyncio
import http.client
import io
import json
import logging
import threading
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from email.message import Message
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

import pytest
import sandboxed_gym.host.models as host_models
import sandboxed_gym.orchestrator as orchestrator
from sandboxed_gym.config import BrokerEndpoint
from sandboxed_gym.host.models import GymHostHandle
from sandboxed_gym.orchestrator import RolloutTransportError, SandboxedGymSession
from sandboxed_gym.run_sync import run_coro_sync
from sandboxed_gym.runtime import gym_host_runtime as runtime
from sandboxed_gym.serve_config import SandboxedGymServeConfig

ROLLOUT_URL = "http://host/rollouts/run"


def _session(**sandbox_overrides: Any) -> SandboxedGymSession:
    cfg = SandboxedGymServeConfig.model_validate(
        {
            "job_id": "job-1",
            "sandbox": {
                "image": "runtime:dev",
                "network_policy": {"egress_allow": []},
                "environment_pvc_claim": "env",
                "workspace_pvc_claim": "work",
                "rollout_retry_backoff_s": 0,
                **sandbox_overrides,
            },
        }
    )
    return SandboxedGymSession(
        cfg=cfg,
        broker_server=MagicMock(),
        broker=BrokerEndpoint(url="http://broker:1", host="broker", port=1, token="t"),
        host_provider=MagicMock(),
        host=GymHostHandle(host_id="h1", health_url="http://host/health", rollout_url=ROLLOUT_URL, headers={}),
    )


def _answer_with(monkeypatch: pytest.MonkeyPatch, open_fn: Any) -> None:
    """Send what ``open_host`` would put on the wire to ``open_fn(request, timeout=...)`` instead."""
    monkeypatch.setattr(host_models, "build_opener", lambda *handlers: SimpleNamespace(open=open_fn))


def _http_error(status: int, body: dict[str, Any]) -> urllib.error.HTTPError:
    payload = io.BytesIO(json.dumps(body).encode())
    return urllib.error.HTTPError(ROLLOUT_URL, status, "err", Message(), payload)


def _responds(monkeypatch: pytest.MonkeyPatch, results: list[Any]) -> list[list[dict]]:
    """Record each chunk posted and answer it with ``results``."""
    posted: list[list[dict]] = []

    def _post(self: SandboxedGymSession, chunk: list[dict]) -> list[Any]:
        posted.append(chunk)
        return results

    monkeypatch.setattr(SandboxedGymSession, "_post_chunk", _post)
    return posted


# --------------------------------------------------------------------------------------------
# Chunking
# --------------------------------------------------------------------------------------------


def test_list_entries_reads_the_host_entries_route(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: dict[str, Any] = {}

    class _Response:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def read(self) -> bytes:
            return json.dumps({"entries": {"clevr_agent": ["responses_api_agents"]}}).encode()

    def _open(request, timeout):
        captured["url"] = request.full_url
        captured["method"] = request.get_method()
        captured["timeout"] = timeout
        return _Response()

    _answer_with(monkeypatch, _open)

    entries = _session().list_entries()

    assert entries == {"clevr_agent": ["responses_api_agents"]}
    assert captured == {"url": "http://host/entries", "method": "GET", "timeout": 30}


def test_list_entries_keeps_a_proxy_path_prefix(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: dict[str, Any] = {}

    class _Response:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def read(self) -> bytes:
            return json.dumps({"entries": {"clevr_agent": ["responses_api_agents"]}}).encode()

    def _open(request, timeout):
        captured["url"] = request.full_url
        del timeout
        return _Response()

    _answer_with(monkeypatch, _open)
    session = _session()
    session.host = GymHostHandle(
        host_id="h1",
        health_url="http://host/sandboxes/abc/health",
        rollout_url=ROLLOUT_URL,
        headers={},
    )

    assert session.list_entries() == {"clevr_agent": ["responses_api_agents"]}
    assert captured["url"] == "http://host/sandboxes/abc/entries"


def test_a_batch_is_split_into_bounded_chunks(monkeypatch: pytest.MonkeyPatch) -> None:
    """Request duration and response size have to track the chunk, not the batch.

    A whole batch in one POST is what puts the request over the proxy's cap and the response over
    max_response_bytes at the same time, with nothing to lower but the batch itself.
    """
    posted = _responds(monkeypatch, [{"reward": 1.0}])
    session = _session(rollout_chunk_size=2)

    results = session.run_rollouts([{"id": index} for index in range(5)])

    # Sizes sorted, not in dispatch order: chunks go out concurrently, so which one records itself
    # first is thread scheduling. What is guaranteed is the partition -- every example sent once.
    assert sorted(len(chunk) for chunk in posted) == [1, 2, 2]
    assert sorted(row["id"] for chunk in posted for row in chunk) == list(range(5))
    assert len(results) == 3  # one stub result per chunk


def test_each_chunk_reports_its_results_as_it_returns(monkeypatch: pytest.MonkeyPatch) -> None:
    """Progress follows the chunks: the caller sees results before the whole batch is back."""

    def _post(self: SandboxedGymSession, chunk: list[dict]) -> list[Any]:
        return [{"id": row["id"]} for row in chunk]

    monkeypatch.setattr(SandboxedGymSession, "_post_chunk", _post)
    reported: list[list[Any]] = []

    async def on_results(results: list[Any]) -> None:
        reported.append(results)

    results = run_coro_sync(
        _session(rollout_chunk_size=2).arun_rollouts([{"id": index} for index in range(5)], on_results=on_results)
    )

    assert sorted(len(chunk) for chunk in reported) == [1, 2, 2]
    assert sorted(result["id"] for chunk in reported for result in chunk) == list(range(5))
    assert len(results) == 5


def test_a_failing_results_callback_never_fails_the_batch(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    _responds(monkeypatch, [{"reward": 1.0}])

    async def on_results(results: list[Any]) -> None:
        raise RuntimeError("status details unreachable")

    with caplog.at_level(logging.WARNING):
        results = run_coro_sync(_session().arun_rollouts([{"id": 1}], on_results=on_results))

    assert results == [{"reward": 1.0}]
    assert "could not report its results' progress" in caplog.text


def test_an_empty_batch_is_refused() -> None:
    with pytest.raises(ValueError, match="must not be empty"):
        _session().run_rollouts([])


def test_concurrency_is_bounded_by_max_in_flight(monkeypatch: pytest.MonkeyPatch) -> None:
    """Chunks must run concurrently, but only so many at once.

    Asserts the peak is exactly the limit, not merely under it: a stub that returned instantly
    would never overlap, and the test would pass just as well against unbounded fan-out.
    """
    lock = threading.Lock()
    in_flight = 0
    peak = 0

    def _post(self: SandboxedGymSession, chunk: list[dict]) -> list[Any]:
        nonlocal in_flight, peak
        with lock:
            in_flight += 1
            peak = max(peak, in_flight)
        time.sleep(0.05)
        with lock:
            in_flight -= 1
        return [{"reward": 1.0}]

    monkeypatch.setattr(SandboxedGymSession, "_post_chunk", _post)
    _session(rollout_chunk_size=1, rollout_max_in_flight=2).run_rollouts([{"id": i} for i in range(8)])

    assert peak == 2


# --------------------------------------------------------------------------------------------
# What a running batch says about itself
# --------------------------------------------------------------------------------------------


def test_a_chunk_announces_itself_before_it_goes_out(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """A chunk that never comes back is the case worth logging, and only a line written
    before the POST can cover it.

    Asserted through a chunk that fails rather than one that hangs, because both reach the
    completion log the same way -- they don't. A test that let the POST succeed would pass
    against a log line written afterwards.
    """

    def _post(self: SandboxedGymSession, chunk: list[dict]) -> list[Any]:
        raise RolloutTransportError("host is gone", retryable=False, origin="sandbox")

    monkeypatch.setattr(SandboxedGymSession, "_post_chunk", _post)
    caplog.set_level(logging.INFO, logger="sandboxed_gym.orchestrator")

    with pytest.raises(RolloutTransportError):
        _session(rollout_chunk_size=2).run_rollouts([{"id": i} for i in range(2)])

    assert "rollout chunk 1/1: POST 2 example(s)" in caplog.text
    # The chunk never returned, so nothing should claim it did.
    assert "result(s) in" not in caplog.text


def test_a_retried_chunk_names_the_attempt(monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
    """Two identical POST lines for one chunk would read as two chunks."""
    attempts = 0

    def _post(self: SandboxedGymSession, chunk: list[dict]) -> list[Any]:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise RolloutTransportError("dropped", retryable=True, origin="proxy")
        return [{"reward": 1.0}]

    monkeypatch.setattr(SandboxedGymSession, "_post_chunk", _post)
    caplog.set_level(logging.INFO, logger="sandboxed_gym.orchestrator")

    _session(rollout_chunk_size=1, rollout_max_attempts=2).run_rollouts([{"id": 0}])

    assert "rollout chunk 1/1: POST 1 example(s)\n" in caplog.text + "\n"
    assert "(attempt 2/2)" in caplog.text


# --------------------------------------------------------------------------------------------
# Who refused the rollout
# --------------------------------------------------------------------------------------------


def test_a_host_error_is_attributed_to_the_sandbox_and_not_retried(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The host answered, so the environment failed: deterministic, and a retry only costs time.

    Drives the real ``_post_chunk`` by failing the HTTP call, so the classification under test is
    the one production runs rather than a re-implementation of it.
    """
    attempts = 0

    def _urlopen(request, timeout=None):
        nonlocal attempts
        attempts += 1
        raise _http_error(500, {"error": {"code": "internal", "message": "env exploded"}})

    _answer_with(monkeypatch, _urlopen)

    with pytest.raises(RolloutTransportError) as excinfo:
        _session().run_rollouts([{"id": 1}])

    assert excinfo.value.origin == "sandbox"
    assert "env exploded" in str(excinfo.value)
    assert attempts == 1, "a sandbox-reported error must not be retried"


def test_an_error_body_that_cannot_be_read_is_not_retried(monkeypatch: pytest.MonkeyPatch) -> None:
    """Without its body, a failure can't be told from a proxy that gave up on work the host is still doing.

    A rollout has no id to deduplicate a resend against, so resending could run its examples twice. The
    status stays in the message.
    """

    class _CutOff(io.BytesIO):
        def read(self, *args: Any) -> bytes:
            raise http.client.IncompleteRead(b"")

    attempts = 0

    def _urlopen(request, timeout=None):
        nonlocal attempts
        attempts += 1
        raise urllib.error.HTTPError(ROLLOUT_URL, 502, "bad gateway", Message(), _CutOff())

    _answer_with(monkeypatch, _urlopen)

    with pytest.raises(RolloutTransportError) as excinfo:
        _session(rollout_max_attempts=3).run_rollouts([{"id": 1}])

    assert attempts == 1
    assert not excinfo.value.retryable
    assert "502" in str(excinfo.value)


def test_a_transport_failure_reaching_no_host_is_retried(monkeypatch: pytest.MonkeyPatch) -> None:
    """A connection that never landed is the case a retry genuinely fixes."""
    attempts = 0

    def _urlopen(request, timeout=None):
        nonlocal attempts
        attempts += 1
        raise urllib.error.URLError("connection refused")

    _answer_with(monkeypatch, _urlopen)

    with pytest.raises(RolloutTransportError) as excinfo:
        _session(rollout_max_attempts=2).run_rollouts([{"id": 1}])

    assert attempts == 2
    assert excinfo.value.origin == "proxy"


def test_a_proxy_error_is_attributed_to_the_proxy(monkeypatch: pytest.MonkeyPatch) -> None:
    """The proxy's envelope is flat, and empty when its read timeout fires.

    Matching only the host's nested envelope would let this fall through every branch and surface
    as an unexpected response shape -- a parser bug with no message, for the failure most likely
    to happen in production.
    """
    session = _session()
    error = session._transport_error(json.dumps({"code": "timeout", "message": ""}), 504, [{}], 0.0)

    assert error.origin == "proxy"
    assert not error.retryable
    assert "rejected by the sandbox proxy" in str(error)


def test_an_unrecognised_body_stays_retryable(monkeypatch: pytest.MonkeyPatch) -> None:
    """Neither envelope means the request died in transit, which a retry can genuinely fix."""
    session = _session()
    error = session._transport_error("<html>502 Bad Gateway</html>", 502, [{}], 0.0)

    assert error.origin == "proxy"
    assert error.retryable
    assert "502 Bad Gateway" in str(error)


def test_a_200_carrying_an_error_is_a_sandbox_failure() -> None:
    """The host commits its status line before the work finishes, so a late failure rides the body.

    Reading only the status would treat this as a successful batch and hand the caller an
    ``error`` dict where results were expected.
    """
    session = _session()

    with pytest.raises(RolloutTransportError) as excinfo:
        session._decode_results(json.dumps({"error": {"code": "deadline_exceeded"}}).encode())

    assert excinfo.value.origin == "sandbox"
    assert not excinfo.value.retryable


@pytest.mark.parametrize("status", [200, 503])
def test_a_host_reported_error_carries_the_hosts_output(status: int) -> None:
    """The output tail is what says why the host failed; the code alone does not."""
    session = _session()
    envelope = {"error": {"code": "bootstrap_failed", "message": "not ready", "host_output_tail": ["No module"]}}

    if status == 200:
        with pytest.raises(RolloutTransportError) as excinfo:
            session._decode_results(json.dumps(envelope).encode())
        error = excinfo.value
    else:
        error = session._transport_error(json.dumps(envelope), status, [{}], 0.0)

    assert error.origin == "sandbox"
    assert "bootstrap_failed" in str(error)
    assert "--- gym host output (1 lines) ---\nNo module" in str(error)


def test_heartbeat_whitespace_does_not_break_decoding() -> None:
    """The host pads the body while it works; that padding reaches this decoder verbatim."""
    session = _session()

    assert session._decode_results(b'    {"results": [{"reward": 1.0}]}') == [{"reward": 1.0}]


# --------------------------------------------------------------------------------------------
# Retry
# --------------------------------------------------------------------------------------------


def test_a_transport_failure_is_retried_to_the_attempt_limit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    attempts = 0

    def _post(self: SandboxedGymSession, chunk: list[dict]) -> list[Any]:
        nonlocal attempts
        attempts += 1
        raise RolloutTransportError("in transit", retryable=True, origin="proxy")

    monkeypatch.setattr(SandboxedGymSession, "_post_chunk", _post)

    with pytest.raises(RolloutTransportError) as excinfo:
        _session(rollout_max_attempts=3).run_rollouts([{"id": 1}])

    assert attempts == 3
    assert "failed after 3 attempt(s)" in str(excinfo.value)


def test_a_retry_that_succeeds_returns_the_batch(monkeypatch: pytest.MonkeyPatch) -> None:
    attempts = 0

    def _post(self: SandboxedGymSession, chunk: list[dict]) -> list[Any]:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise RolloutTransportError("in transit", retryable=True, origin="proxy")
        return [{"reward": 1.0}]

    monkeypatch.setattr(SandboxedGymSession, "_post_chunk", _post)

    assert _session().run_rollouts([{"id": 1}]) == [{"reward": 1.0}]


def test_every_chunk_failing_points_at_the_host(monkeypatch: pytest.MonkeyPatch) -> None:
    """One bad chunk is a request problem; all of them is the sandbox, and reads very differently."""

    def _post(self: SandboxedGymSession, chunk: list[dict]) -> list[Any]:
        raise RolloutTransportError("gone", retryable=False, origin="proxy")

    monkeypatch.setattr(SandboxedGymSession, "_post_chunk", _post)

    with pytest.raises(RolloutTransportError) as excinfo:
        _session(rollout_chunk_size=1).run_rollouts([{"id": 1}, {"id": 2}])

    assert "Every chunk failed" in str(excinfo.value)
    assert "2 of 2" in str(excinfo.value)


def test_a_body_that_dies_mid_read_is_not_retried(monkeypatch: pytest.MonkeyPatch) -> None:
    """Reaching a body means the host accepted the chunk and started running it.

    The host answers ``200`` only after ``submit_rollouts`` is under way, and it has no request id
    to deduplicate against, so retrying here runs the same examples a second time while the first
    is still going. Duplicated generation and duplicated environment side effects are worse than a
    failed chunk. The failure is still *classified* -- it carries the chunk, the URL and the
    elapsed time -- it just does not go round again.
    """
    attempts = 0

    class _DyingResponse:
        def __enter__(self):
            return self

        def __exit__(self, *exc_info):
            return False

        def read(self):
            raise ConnectionResetError("connection reset by peer")

    def _urlopen(request, timeout=None):
        nonlocal attempts
        attempts += 1
        return _DyingResponse()

    _answer_with(monkeypatch, _urlopen)

    with pytest.raises(RolloutTransportError) as excinfo:
        _session(rollout_max_attempts=3).run_rollouts([{"id": 1}])

    assert attempts == 1, "a chunk the host had already accepted was sent again"
    assert excinfo.value.origin == "proxy"
    assert not excinfo.value.retryable
    assert "ConnectionResetError" in str(excinfo.value)


def test_a_connection_that_never_landed_is_still_retried(monkeypatch: pytest.MonkeyPatch) -> None:
    """The counterpart: no response headers means the host never began the chunk.

    This is the case a retry genuinely fixes, and the one that must survive the restriction above.
    """
    attempts = 0

    def _urlopen(request, timeout=None):
        nonlocal attempts
        attempts += 1
        raise urllib.error.URLError("connection refused")

    _answer_with(monkeypatch, _urlopen)

    with pytest.raises(RolloutTransportError):
        _session(rollout_max_attempts=2).run_rollouts([{"id": 1}])

    assert attempts == 2


def test_a_heartbeat_only_body_names_the_host_as_the_failure() -> None:
    """A host that dies mid-batch leaves exactly this: a 200, some padding, then nothing.

    ``json.loads`` alone would call it malformed JSON, which reads as a response-contract bug and
    sends the reader to the wrong system. It is the sandbox having gone away.
    """
    session = _session()

    with pytest.raises(RolloutTransportError) as excinfo:
        session._decode_results(b"    ", 42.0)

    assert excinfo.value.origin == "sandbox"
    assert not excinfo.value.retryable
    assert "OOMKilled" in str(excinfo.value)


def test_an_empty_body_names_both_causes_rather_than_picking_one() -> None:
    """Zero bytes is produced by a dead host *and* by a request the proxy truncated.

    A heartbeatless image cut at the proxy's cap and a host OOMKilled mid-batch both land here.
    Without a Content-Length the body ends at the close either way, so the client cannot tell them
    apart and must not claim to.
    """
    session = _session()

    with pytest.raises(RolloutTransportError) as excinfo:
        session._decode_results(b"", 180.0)

    message = str(excinfo.value)
    assert "OOMKill" in message
    assert "sandbox.image" in message


def test_an_empty_body_mid_range_does_not_blame_the_image_alone() -> None:
    session = _session()

    with pytest.raises(RolloutTransportError) as excinfo:
        session._decode_results(b"", 60.0)

    assert "OOMKill" in str(excinfo.value)


def test_an_empty_body_that_arrived_fast_blames_the_sandbox_alone() -> None:
    session = _session()

    with pytest.raises(RolloutTransportError) as excinfo:
        session._decode_results(b"", 2.0)

    message = str(excinfo.value)
    assert excinfo.value.origin == "sandbox"
    assert "OOMKilled" in message
    assert "sandbox.image" not in message


def test_a_malformed_non_empty_body_is_a_contract_failure() -> None:
    """Distinct from the above, and deliberately not retried: the host said something wrong."""
    session = _session()

    with pytest.raises(RolloutTransportError) as excinfo:
        session._decode_results(b"<html>gateway</html>")

    assert not excinfo.value.retryable
    assert "not JSON" in str(excinfo.value)


def test_a_non_utf8_body_is_a_contract_failure_not_a_decode_crash() -> None:
    """An uncaught decode raises UnicodeDecodeError, which is not a RolloutTransportError.

    ``_post_chunk_with_retries`` only catches RolloutTransportError, so anything else reaches
    ``_post_all_chunks`` and is re-raised as a bug in this process -- losing the chunk label and
    the sandbox attribution for a failure the host produced.
    """
    session = _session()

    with pytest.raises(RolloutTransportError) as excinfo:
        session._decode_results(b'{"results": ["\xff"]}')

    assert excinfo.value.origin == "sandbox"
    assert not excinfo.value.retryable
    assert "not UTF-8" in str(excinfo.value)


_DIGIT_LIMIT_BODY = b"1" * 5000
_DEEPLY_NESTED_BODY = b"[" * 100_000 + b"]" * 100_000


def _json_refuses(body: bytes) -> bool:
    try:
        json.loads(body)
    except (ValueError, RecursionError):
        return True
    return False


def test_a_json_refusal_that_is_not_a_decode_error_is_a_contract_failure() -> None:
    """``json`` has refusals that are not ``JSONDecodeError``, and they escape a narrow catch.

    The body is well within ``max_response_bytes``, so nothing upstream stops it.
    """
    with pytest.raises(RolloutTransportError) as excinfo:
        _session()._decode_results(_DIGIT_LIMIT_BODY)

    assert excinfo.value.origin == "sandbox"
    assert not excinfo.value.retryable


@pytest.mark.skipif(
    not _json_refuses(_DEEPLY_NESTED_BODY),
    reason="this interpreter parses the nesting: Python 3.14 bounds recursion by stack size, not depth",
)
def test_json_refusing_deep_nesting_is_a_contract_failure() -> None:
    """Where ``json`` raises ``RecursionError`` on deep nesting, it is classified like a decode error."""
    with pytest.raises(RolloutTransportError) as excinfo:
        _session()._decode_results(_DEEPLY_NESTED_BODY)

    assert excinfo.value.origin == "sandbox"
    assert not excinfo.value.retryable


def test_a_non_list_results_field_is_a_contract_failure() -> None:
    """``{"results": null}`` would raise TypeError from ``list(None)`` and escape the same way."""
    session = _session()

    with pytest.raises(RolloutTransportError) as excinfo:
        session._decode_results(b'{"results": null}')

    assert excinfo.value.origin == "sandbox"
    assert not excinfo.value.retryable
    assert "not a list" in str(excinfo.value)


def test_a_top_level_scalar_response_is_a_contract_failure() -> None:
    """The host produced it, so it is attributed to the sandbox like every other bad envelope."""
    session = _session()

    with pytest.raises(RolloutTransportError) as excinfo:
        session._decode_results(b"42")

    assert excinfo.value.origin == "sandbox"
    assert not excinfo.value.retryable
    assert "unexpected rollout response shape" in str(excinfo.value)


def test_a_bug_in_this_process_is_not_disguised_as_a_transport_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Wrapping every failure would give a programming error a plausible origin and retryable flag.

    It also swallows the stack that explains it, which is how a missing method once read as a
    sandbox that had stopped answering.
    """

    def _post(self: SandboxedGymSession, chunk: list[dict]) -> list[Any]:
        raise AttributeError("no such method")

    monkeypatch.setattr(SandboxedGymSession, "_post_chunk", _post)

    with pytest.raises(AttributeError, match="no such method"):
        _session().run_rollouts([{"id": 1}])


def _single_slot_session(**settings):
    return _session(rollout_chunk_size=1, rollout_max_attempts=1, rollout_admission_window_s=160, **settings)


@pytest.mark.parametrize("delivery", ["possibly_delivered", "delivered", None, "not_sent"])
def test_slot_reuse_requires_a_finished_or_unsent_request(monkeypatch, delivery):
    session = _single_slot_session(rollout_max_in_flight=1)
    seen = []

    def post(chunk):
        seen.append(chunk[0]["id"])
        record = {"delivery": delivery} if delivery else {}
        row = {"_ng_failure_class": "transport", "_ng_failure_record": record, "capture": "private"}
        return [{**row, "_nhx_collector_record": row}]

    monkeypatch.setattr(session, "_post_chunk", post)
    examples = [{"id": 0}, {"id": 1}]
    if delivery in ("not_sent", "delivered"):
        assert len(session.run_rollouts(examples)) == 2
        assert seen == [0, 1]
    else:
        assert all(row["_ng_omitted"] for row in session.run_rollouts(examples)[1:])
        assert seen == [0]


@pytest.mark.parametrize("recorded", [False, True])
def test_single_slot_refills_only_on_collector_evidence(monkeypatch, recorded):
    """Without the collector record, a successful reply cannot prove the slot is free (dev-blue gym-skills)."""
    session = _single_slot_session(rollout_max_in_flight=1)
    seen = []

    def post(chunk):
        seen.append(chunk[0]["id"])
        row = {"id": chunk[0]["id"], "reward": 1.0}
        return [{**row, "_nhx_collector_record": row} if recorded else row]

    monkeypatch.setattr(session, "_post_chunk", post)
    examples = [{"id": index} for index in range(4)]
    if recorded:
        assert len(session.run_rollouts(examples)) == 4
        assert seen == [0, 1, 2, 3]
    else:
        assert all(row["_ng_omitted"] for row in session.run_rollouts(examples)[1:])
        assert seen == [0]


def _rows(count):
    return [{"_ng_task_index": i, "_ng_rollout_index": 0, "_ng_rollout_id": f"r{i}"} for i in range(count)]


@pytest.mark.parametrize(
    "record",
    [{"_ng_rollout_id": "other"}, {"_ng_task_index": False}, {"_ng_rollout_id": None}, {"reward": 0}],
    ids=["other-rollout", "wrong-type", "no-id", "other-reward"],
)
def test_conflicting_collector_evidence_stops_the_run_before_the_next_row(monkeypatch, record):
    session = _single_slot_session(rollout_max_in_flight=1)
    seen = []

    def post(chunk):
        seen.append(chunk[0]["_ng_task_index"])
        row = {**chunk[0], "reward": 1}
        return [{**row, "_nhx_collector_record": {**row, **record}}]

    monkeypatch.setattr(session, "_post_chunk", post)
    with pytest.raises(ValueError, match="Conflicting collector"):
        session.run_rollouts(_rows(2))
    assert seen == [0]


@pytest.mark.parametrize(
    "evidence, reused",
    [
        ({"reward": 0}, True),
        ({"_ng_failure_class": "transport", "_ng_failure_record": {"delivery": "not_sent"}}, True),
        ({"_ng_failure_class": "agent"}, False),
        ({"_ng_failure_class": "agent_run_error", "_ng_failure_record": {"delivery": "delivered"}}, True),
        (
            {"_ng_failure_class": "harness_termination_unconfirmed", "_ng_failure_record": {"delivery": "delivered"}},
            False,
        ),
        (
            {
                "_ng_failure_class": "agent_timeout",
                "_ng_failure_record": {"delivery": "delivered"},
                "_ng_failure_events": {"a": {"failure_kind": "harness_termination_unconfirmed"}},
            },
            False,
        ),
        ({"reward": 1, "mask_sample": True}, False),
        ({"execute_only": True}, False),
    ],
    ids=[
        "completed",
        "not-sent",
        "failed",
        "failed-delivered",
        "still-running",
        "still-running-event",
        "unconfirmed",
        "no-reward",
    ],
)
def test_each_outcome_frees_or_retires_the_slot(monkeypatch, evidence, reused):
    session = _single_slot_session(rollout_max_in_flight=1)
    seen = []

    def post(chunk):
        seen.append(chunk[0]["_ng_task_index"])
        row = {**chunk[0], **evidence}
        return [{**row, "_nhx_collector_record": row}]

    monkeypatch.setattr(session, "_post_chunk", post)
    session.run_rollouts(_rows(2))
    assert seen == ([0, 1] if reused else [0])


@pytest.mark.parametrize("source", ["reply", "record"])
@pytest.mark.parametrize(
    "marker",
    [
        {"_ng_failure_class": "harness_termination_unconfirmed"},
        {"_ng_failure_events": {"a": {"failure_kind": "harness_termination_unconfirmed"}}},
    ],
    ids=["class", "event"],
)
def test_an_unconfirmed_termination_in_either_source_retires_the_slot(monkeypatch, source, marker):
    session = _single_slot_session(rollout_max_in_flight=1)
    seen = []

    def post(chunk):
        seen.append(chunk[0]["_ng_task_index"])
        row = {**chunk[0], "_ng_failure_class": "agent_timeout", "_ng_failure_record": {"delivery": "delivered"}}
        reply, record = ({**row, **marker}, row) if source == "reply" else (row, {**row, **marker})
        return [{**reply, "_nhx_collector_record": record}]

    monkeypatch.setattr(session, "_post_chunk", post)
    session.run_rollouts(_rows(2))
    assert seen == [0]


def test_a_reply_alone_cannot_prove_its_request_was_not_sent(monkeypatch):
    session = _single_slot_session(rollout_max_in_flight=1)
    seen = []

    def post(chunk):
        seen.append(chunk[0]["_ng_task_index"])
        return [{**chunk[0], "_ng_failure_class": "transport", "_ng_failure_record": {"delivery": "not_sent"}}]

    monkeypatch.setattr(session, "_post_chunk", post)
    assert session.run_rollouts(_rows(2))[1]["_ng_omitted"]
    assert seen == [0]


@pytest.mark.parametrize("oversized", ["request", "response"])
def test_only_a_row_refused_before_sending_keeps_its_slot(monkeypatch, oversized):
    """Both limits report ``origin="client"``, but an oversized response means the row already ran."""
    session = _single_slot_session(rollout_max_in_flight=1, max_request_bytes=1000, max_response_bytes=1000)
    seen = []

    def answer(request, timeout):
        (row,) = json.loads(request.data)["examples"]
        seen.append(row["_ng_task_index"])
        row = {**row, "reward": 1}
        padding = "x" * 2000 if oversized == "response" and len(seen) == 1 else ""
        return io.BytesIO(json.dumps({"results": [{**row, "_nhx_collector_record": row, "pad": padding}]}).encode())

    _answer_with(monkeypatch, answer)
    first, *rest = _rows(3)
    if oversized == "request":
        first["pad"] = "x" * 2000
    rows = session.run_rollouts([first, *rest])
    classes = [row.get("_ng_failure_class") for row in rows]
    if oversized == "request":
        assert seen == [1, 2]
        assert classes == ["request_too_large", None, None]
        assert "pad" not in rows[0]
    else:
        assert seen == [0]
        assert classes == ["unconfirmed_collection", "skipped", "skipped"]


def test_rollout_slots_refill_one_at_a_time_and_retire_after_lost_reply(monkeypatch):
    session = _single_slot_session(rollout_max_in_flight=3)
    overlap = threading.Barrier(3, timeout=5)
    fourth = threading.Event()
    completed = []

    def post(chunk):
        index = chunk[0]["id"]
        if index < 3:
            overlap.wait()
        if index == 0:
            raise RolloutTransportError("reply lost", retryable=True, origin="proxy")
        if index == 1:
            assert fourth.wait(5)
        if index == 3:
            fourth.set()
        return [{"id": index, "reward": 1, "_nhx_collector_record": {"reward": 1}}]

    async def report(rows):
        completed.extend(row["id"] for row in rows if "reward" in row)

    monkeypatch.setattr(session, "_post_chunk", post)
    rows = run_coro_sync(session.arun_rollouts([{"id": i} for i in range(5)], on_results=report))
    assert len(rows) == 5
    assert sum(r.get("_ng_failure_class") == "unconfirmed_collection" for r in rows) == 1
    assert sorted(completed) == [1, 2, 3, 4]


def test_progress_gets_every_row_that_failed_but_none_that_was_skipped(monkeypatch):
    session = _single_slot_session(rollout_max_in_flight=1, max_request_bytes=1000)
    reported = []

    def answer(request, timeout):
        raise TimeoutError("reply lost")

    async def report(rows):
        reported.extend(rows)

    _answer_with(monkeypatch, answer)
    oversized, lost, skipped = _rows(3)
    oversized["pad"] = "x" * 2000
    rows = run_coro_sync(session.arun_rollouts([oversized, lost, skipped], on_results=report))
    assert [row["_ng_failure_class"] for row in rows] == ["request_too_large", "unconfirmed_collection", "skipped"]
    assert reported == rows[:2]


def test_a_bounded_rollout_is_given_up_when_the_host_stops_answering(monkeypatch):
    """Nothing the host does or fails to do can hold a slot past the deadline kept on this side."""
    session = _single_slot_session(rollout_max_in_flight=2, rollout_timeout_s=0.1)
    monkeypatch.setattr(orchestrator, "_LOST_REPLY_GRACE_S", 0.1)
    release = threading.Event()
    seen, reported, daemons = [], [], []

    def post(chunk):
        (row,) = chunk
        seen.append(row["_ng_task_index"])
        daemons.append(threading.current_thread().daemon)
        if row["_ng_task_index"] == 0:
            release.wait(30)
        return [{**row, "reward": 1, "_nhx_collector_record": {**row, "reward": 1}}]

    async def report(rows):
        reported.extend(rows)

    monkeypatch.setattr(session, "_post_chunk", post)
    started = time.monotonic()
    try:
        rows = run_coro_sync(session.arun_rollouts(_rows(4), on_results=report))
    finally:
        release.set()
    assert time.monotonic() - started < 10
    assert {row["_ng_task_index"]: row.get("_ng_failure_class") for row in rows} == {
        0: "unconfirmed_collection",
        1: None,
        2: None,
        3: None,
    }
    assert sorted(seen) == [0, 1, 2, 3] and len(reported) == 4
    # Python waits for any other thread at exit, so an abandoned request would keep the finished job alive.
    assert all(daemons)


def test_a_rollout_outside_an_admission_window_has_no_deadline_on_this_side(monkeypatch):
    session = _session(rollout_timeout_s=0.01)
    monkeypatch.setattr(orchestrator, "_LOST_REPLY_GRACE_S", 0.01)

    def post(chunk):
        time.sleep(0.2)
        return chunk

    monkeypatch.setattr(session, "_post_chunk", post)
    assert session.run_rollouts([{"id": 1}]) == [{"id": 1}]


def test_rollout_slots_recheck_time_before_each_admission(monkeypatch):
    session = _single_slot_session(rollout_max_in_flight=1)
    now = [0]
    seen = []

    def post(chunk):
        seen.append(chunk[0]["id"])
        now[0] += 161
        return [{"reward": 1, "_nhx_collector_record": {"reward": 1}}]

    monkeypatch.setattr(session, "_post_chunk", post)
    monkeypatch.setattr(session, "_clock", lambda: now[0])
    rows = session.run_rollouts([{"id": 0}, {"id": 1}])
    assert rows[1]["_ng_omitted"] and rows[1]["_ng_failure_class"] == "skipped"
    assert seen == [0]


def test_a_conflict_stops_every_row_not_yet_sent(monkeypatch):
    session = _single_slot_session(rollout_max_in_flight=3)
    seen = []
    started = threading.Barrier(3, timeout=5)

    def post(chunk):
        seen.append(chunk[0]["_ng_task_index"])
        # Every slot sends at once. A row waiting for the shared pool's one thread would break the barrier.
        started.wait()
        return [{**chunk[0], "_ng_rollout_id": "other", "reward": 1}]

    async def collect():
        asyncio.get_running_loop().set_default_executor(ThreadPoolExecutor(1))
        return await session.arun_rollouts(_rows(8))

    monkeypatch.setattr(session, "_post_chunk", post)
    with pytest.raises(ValueError, match="Conflicting rollout identity"):
        run_coro_sync(collect())
    assert sorted(seen) == [0, 1, 2]


def test_cancelling_a_bounded_run_does_not_wait_for_a_request_in_flight(monkeypatch):
    session = _single_slot_session(rollout_max_in_flight=1)
    seen = []
    sent, release = threading.Event(), threading.Event()

    def post(chunk):
        seen.append(chunk[0]["_ng_task_index"])
        sent.set()
        release.wait(30)
        return []

    async def cancel():
        run = asyncio.create_task(session.arun_rollouts(_rows(3)))
        assert await asyncio.to_thread(sent.wait, 5)
        run.cancel()
        with pytest.raises(asyncio.CancelledError):
            await run

    monkeypatch.setattr(session, "_post_chunk", post)
    started = time.monotonic()
    try:
        # Closing the loop waits for the shared pool, so this also proves the request is not in it.
        asyncio.run(cancel())
        assert time.monotonic() - started < 10
    finally:
        release.set()
    assert seen == [0]


@pytest.mark.parametrize("count, slots", [(3, 3), (113, 8)])
def test_transport_failure_preserves_siblings_without_replay(monkeypatch, count, slots):
    session = _single_slot_session(rollout_max_in_flight=slots)
    inputs = [{"_ng_task_index": i, "_ng_rollout_index": 0, "_ng_rollout_id": f"r{i}"} for i in range(count)]
    seen = []

    def post(chunk):
        (row,) = chunk
        i = row["_ng_task_index"]
        seen.append(i)
        if i == 1:
            raise RolloutTransportError("lost", retryable=True, origin="proxy")
        return [dict(row, reward=i % 2, _nhx_collector_record=dict(row, reward=i % 2))]

    monkeypatch.setattr(session, "_post_chunk", post)
    rows = session.run_rollouts(inputs)
    assert sorted(seen) == list(range(count))
    assert len(rows) == count
    assert [row for row in rows if "reward" not in row] == [dict(inputs[1], _ng_failure_class="unconfirmed_collection")]
    monkeypatch.setattr(session, "_post_chunk", lambda chunk: [dict(chunk[0], _ng_task_index=False)])
    with pytest.raises(ValueError, match="identity"):
        session.run_rollouts(inputs[:1])


def test_bounded_rollouts_keep_the_dispatched_id_when_the_agent_omits_it(monkeypatch):
    class Helper:
        def run_examples(self, examples, **kwargs):
            async def reply(row):
                return row, {"response": {}, "reward": 1.0}

            return [reply(row) for row in examples]

    session = _single_slot_session(rollout_max_in_flight=2)
    monkeypatch.setattr(
        session,
        "_post_chunk",
        lambda chunk: runtime.run_rollouts_sync(chunk, None, Helper(), route_failures_to_sidecar=True),
    )
    inputs = [{"_ng_task_index": i, "_ng_rollout_index": 0, "_ng_rollout_id": f"r{i}"} for i in range(2)]
    rows = session.run_rollouts(inputs)
    assert sorted((row["_ng_task_index"], row["_ng_rollout_id"], row["reward"]) for row in rows) == [
        (0, "r0", 1.0),
        (1, "r1", 1.0),
    ]
    monkeypatch.setattr(session, "_post_chunk", lambda chunk: [dict(chunk[0], _ng_rollout_id="foreign")])
    with pytest.raises(ValueError, match="identity"):
        session.run_rollouts(inputs[:1])


def test_a_lost_reply_logs_its_reason(monkeypatch, caplog):
    session = _single_slot_session(rollout_max_in_flight=1)

    def post(chunk):
        raise RolloutTransportError("connection reset", retryable=False, origin="proxy")

    monkeypatch.setattr(session, "_post_chunk", post)
    with caplog.at_level(logging.WARNING):
        session.run_rollouts(_rows(1))
    assert "connection reset" in caplog.text
