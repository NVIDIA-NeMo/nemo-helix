# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""The taskset-run E2E's driver and checkers, without a cluster.

The driver's timeout, interrupt and cleanup paths run only after a failure, so a green cluster run never exercises
them; the checker tests prove each assertion can still fail.

The checker inputs are built by the factories below, as the CLI prints them, and parsed through the same boundary as
the e2e (``parse_status``, ``parse_results``, ``read_bundle``). A test can't build an input the platform's models
reject, and a model change breaks the factories on the PR that makes it. Their values follow a green run on a
deployed namespace.
"""

import base64
import json
import subprocess
import threading
from collections.abc import Callable, Mapping, Sequence
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from nemo_helix_plugin.client import client as client_module
from nemo_helix_plugin.client.client import NemoClient
from nemo_helix_plugin.client.errors import NemoClientError
from nemo_helix_plugin.client.oidc import NHXOIDCConfig
from nemo_helix_plugin.client.types import PLATFORM_DEFAULT_RETRY_POLICY
from nemo_helix_plugin.jobs.client import JobsClient
from nhx_evals_sdk.agent_eval.scores import AgentEvalTaskScore
from nhx_evals_sdk.agent_eval.trials import AgentEvalTrial
from pydantic import BaseModel

import e2e.taskset_runs_driver as driver_module
from e2e.taskset_runs_driver import (
    BUNDLE_FILES,
    CLEANUP,
    EXPECTED_REWARDS,
    FORMAT_OK,
    REWARD,
    WORKLOAD_SERVICE_ACCOUNT,
    BuildView,
    BundleJob,
    CliFailed,
    Evidence,
    JobPod,
    JobView,
    RunDriver,
    Snapshot,
    build_jobs,
    check_bundle,
    check_cancelled_while_queued,
    check_foreign_job_cancel,
    check_run,
    check_scores,
    check_snapshot,
    check_snapshot_unchanged,
    check_task_jobs,
    check_workload_discovery,
    check_workload_identity,
    cli_contexts,
    last_exception,
    login_hint,
    parse_job_pods,
    parse_results,
    parse_status,
    read_bundle,
    token_subject,
)

RUN = "run-0123456789abcdef"
Respond = Callable[[tuple[str, ...], int | None], subprocess.CompletedProcess[str]]


class Clock:
    """A monotonic clock that only moves when a fake call or sleep moves it."""

    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.now += seconds


class FakeNemo:
    """The ``nemo_run`` fixture: records each call's args and timeout, and answers with ``respond``."""

    def __init__(self, respond: Respond) -> None:
        self.respond = respond
        self.calls: list[tuple[str, ...]] = []
        self.timeouts: list[int | None] = []

    def __call__(
        self, *args: str, workspace: str | None = None, timeout: int | None = 60
    ) -> subprocess.CompletedProcess[str]:
        assert workspace == "ws"
        self.calls.append(args)
        self.timeouts.append(timeout)
        return self.respond(args, timeout)

    def commands(self) -> list[str]:
        """Each call as ``runs <verb>`` (``runs cancel run-…`` for a cancel)."""
        return [" ".join(call[1:3] + (call[3:4] if call[2] in {"cancel", "status"} else ())) for call in self.calls]


def done(stdout: Any = "", returncode: int = 0, stderr: str = "") -> subprocess.CompletedProcess[str]:
    text = stdout if isinstance(stdout, str) else json.dumps(stdout)
    return subprocess.CompletedProcess(["nemo"], returncode, text, stderr)


def page(*runs: dict[str, str], pages: int = 1) -> dict[str, Any]:
    return {"data": list(runs), "pagination": {"page": 1, "total_pages": pages, "total_results": len(runs)}}


def jobs_api(*jobs: dict[str, Any]) -> NemoClient:
    """A client whose Jobs API lists ``jobs``; the default lists none, so no test reaches the network."""

    def handler(request: httpx.Request) -> httpx.Response:
        pagination = {
            "page": 1,
            "page_size": 100,
            "current_page_size": len(jobs),
            "total_pages": 1,
            "total_results": len(jobs),
        }
        return httpx.Response(200, json={"data": list(jobs), "pagination": pagination})

    return NemoClient(base_url="http://platform.test", http_client=httpx.Client(transport=httpx.MockTransport(handler)))


def make_driver(
    tmp_path: Path,
    respond: Respond,
    clock: Clock,
    *,
    time_left: float = 2400,
    client: NemoClient | None = None,
    **kwargs: Any,
) -> tuple[RunDriver, FakeNemo]:
    nemo = FakeNemo(respond)
    driver = RunDriver(
        nemo,
        client or jobs_api(),
        "ws",
        Evidence(tmp_path / "evidence", invocation="inv"),
        end=clock() + time_left,
        clock=clock,
        sleep=clock.sleep,
        **kwargs,
    )
    return driver, nemo


def evidence_file(driver: RunDriver) -> dict[str, Any]:
    return json.loads(driver.evidence.path.read_text())


# --- Auth --------------------------------------------------------------------------------------------------------

_CLI_CONFIG = """\
current_context: local
clusters:
  - {name: local-cluster, base_url: "http://127.0.0.1:18080"}
  - {name: aire-cluster, base_url: "https://nemo-helix.example.com/"}
users:
  - {name: me, type: oauth}
contexts:
  - {name: local, cluster: local-cluster, user: me}
  - {name: aire, cluster: aire-cluster, user: me}
  - {name: dangling, cluster: missing-cluster, user: me}
"""


def test_cli_contexts_maps_names_to_cluster_urls(tmp_path: Path) -> None:
    config = tmp_path / "config.yaml"
    config.write_text(_CLI_CONFIG, encoding="utf-8")
    assert cli_contexts(config) == {"local": "http://127.0.0.1:18080", "aire": "https://nemo-helix.example.com/"}


def test_cli_contexts_without_a_config_file(tmp_path: Path) -> None:
    assert cli_contexts(tmp_path / "missing.yaml") == {}


def test_login_hint_uses_the_users_context_for_the_cluster() -> None:
    hint = login_hint(
        "https://nemo-helix.example.com", {"local": "http://127.0.0.1:18080", "aire": "https://nemo-helix.example.com/"}
    )
    assert "nemo auth login --context aire --base-url https://nemo-helix.example.com\n" in hint
    assert '--access-token "$(nemo --context aire auth token)"' in hint


def test_login_hint_names_a_new_context_after_the_host() -> None:
    hint = login_hint("https://nemo-helix.example.com/", {"local": "http://127.0.0.1:18080"})
    assert "nemo auth login --context nemo-helix.example.com --base-url https://nemo-helix.example.com\n" in hint


# --- Driver ----------------------------------------------------------------------------------------------------


def test_submit_timeout_leaves_key_and_partial_output_in_evidence(tmp_path: Path) -> None:
    def respond(args: tuple[str, ...], timeout: int | None) -> subprocess.CompletedProcess[str]:
        raise subprocess.TimeoutExpired(
            ["nemo"], timeout or 0, output=b"Published taskset ws/ts#sha256:abc (2 of 2 tasks)\n", stderr=b"slow\n"
        )

    driver, _ = make_driver(tmp_path, respond, Clock())
    with pytest.raises(subprocess.TimeoutExpired):
        driver.submit("test_1", "--harbor-dir", "d", cap=900)

    test_1 = evidence_file(driver)["test_1"]
    assert test_1["phase"] == "timed_out"
    assert test_1["key"].startswith("e2e-") and len(test_1["key"]) == 36
    assert test_1["workspace"] == "ws"
    assert test_1["taskset_ref"] == "ws/ts#sha256:abc"
    assert test_1["stderr"] == "slow\n"
    assert driver.unresolved == [test_1["key"]]  # no run ID printed: cancel_open must look for it


def test_submit_timeout_with_a_printed_run_id_resolves_the_key(tmp_path: Path) -> None:
    def respond(args: tuple[str, ...], timeout: int | None) -> subprocess.CompletedProcess[str]:
        raise subprocess.TimeoutExpired(["nemo"], 1, output=f"Run {RUN} accepted: 2 tasks, queued\n".encode())

    driver, _ = make_driver(tmp_path, respond, Clock())
    with pytest.raises(subprocess.TimeoutExpired):
        driver.submit("test_1", cap=900)

    assert evidence_file(driver)["test_1"]["run_id"] == RUN
    assert list(driver.run_ids.values()) == [RUN] and driver.unresolved == []


def test_submit_interrupted_leaves_key_unresolved_for_cancel_open(tmp_path: Path) -> None:
    def respond(args: tuple[str, ...], timeout: int | None) -> subprocess.CompletedProcess[str]:
        raise KeyboardInterrupt

    driver, _ = make_driver(tmp_path, respond, Clock())
    with pytest.raises(KeyboardInterrupt):
        driver.submit("test_1", cap=900)

    test_1 = evidence_file(driver)["test_1"]
    assert test_1["phase"] == "submitting"
    assert driver.unresolved == [test_1["key"]]


def test_submit_returns_the_printed_run_id(tmp_path: Path) -> None:
    driver, nemo = make_driver(
        tmp_path, lambda args, timeout: done(f"Published taskset ws/ts#d (2 of 2 tasks)\nRun {RUN} accepted\n"), Clock()
    )

    assert driver.submit("test_1", "--agent", "oracle", cap=900) == RUN
    assert nemo.calls[0][:5] == ("evals", "runs", "submit", "--agent", "oracle")
    assert nemo.calls[0][-2] == "--idempotency-key"
    assert evidence_file(driver)["test_1"]["phase"] == "submitted"


def test_cancel_open_cancels_known_run_ids_directly(tmp_path: Path) -> None:
    driver, nemo = make_driver(tmp_path, lambda args, timeout: done({"run_id": RUN}), Clock())
    driver.run_ids["k"] = RUN

    driver.cancel_open()

    assert nemo.commands() == [f"runs cancel {RUN}"]
    assert evidence_file(driver)["cleanup"]["cancelled"] == [RUN]


def test_cancel_open_skips_runs_seen_terminal(tmp_path: Path) -> None:
    driver, nemo = make_driver(tmp_path, lambda args, timeout: done(), Clock())
    driver.run_ids["k"] = RUN
    driver.settled.add(RUN)

    driver.cancel_open()

    assert nemo.calls == []


def test_cancel_open_records_truncated_listing(tmp_path: Path) -> None:
    driver, _ = make_driver(tmp_path, lambda args, timeout: done(page(pages=3)), Clock())
    driver.unresolved.append("e2e-key")

    driver.cancel_open()

    cleanup = evidence_file(driver)["cleanup"]
    assert cleanup["truncated"] is True
    assert cleanup["unresolved"] == ["e2e-key"]


def test_cancel_open_finds_a_run_accepted_after_the_first_listing(tmp_path: Path) -> None:
    listings = iter([page(), page({"run_id": RUN, "idempotency_key": "e2e-key"})])

    def respond(args: tuple[str, ...], timeout: int | None) -> subprocess.CompletedProcess[str]:
        return done(next(listings)) if args[2] == "list" else done({"run_id": RUN})

    driver, nemo = make_driver(tmp_path, respond, Clock())
    driver.unresolved.append("e2e-key")

    driver.cancel_open()

    assert nemo.commands() == ["runs list", "runs list", f"runs cancel {RUN}"]
    assert "--page-size" in nemo.calls[0] and "1000" in nemo.calls[0] and "--mine" in nemo.calls[0]
    cleanup = evidence_file(driver)["cleanup"]
    assert cleanup["cancelled"] == [RUN] and cleanup["unresolved"] == []


def test_cancel_open_retries_a_found_run_whose_cancel_failed(tmp_path: Path) -> None:
    cancels = iter([done(returncode=1, stderr="Error: 503"), done({"run_id": RUN})])

    def respond(args: tuple[str, ...], timeout: int | None) -> subprocess.CompletedProcess[str]:
        return done(page({"run_id": RUN, "idempotency_key": "e2e-key"})) if args[2] == "list" else next(cancels)

    driver, nemo = make_driver(tmp_path, respond, Clock())
    driver.unresolved.append("e2e-key")

    driver.cancel_open()

    assert nemo.commands() == ["runs list", f"runs cancel {RUN}", "runs list", f"runs cancel {RUN}"]
    cleanup = evidence_file(driver)["cleanup"]
    assert cleanup["cancelled"] == [RUN] and cleanup["unresolved"] == []
    assert cleanup["errors"] == [f"cancel {RUN}: exit 1: Error: 503"]


def test_cancel_open_leaves_a_foreign_active_run_alone(tmp_path: Path) -> None:
    clock = Clock()
    driver, nemo = make_driver(
        tmp_path, lambda args, timeout: done(page({"run_id": "run-other", "idempotency_key": "e2e-other"})), clock
    )
    driver.unresolved.append("e2e-key")
    started = clock()

    driver.cancel_open()

    assert all(call[2] == "list" for call in nemo.calls)  # polled, never cancelled
    assert clock() - started <= 30
    assert evidence_file(driver)["cleanup"]["unresolved"] == ["e2e-key"]


def test_cancel_open_survives_connection_errors(tmp_path: Path) -> None:
    def respond(args: tuple[str, ...], timeout: int | None) -> subprocess.CompletedProcess[str]:
        if args[2] == "cancel":
            return done(returncode=1, stderr="Error: connection refused")
        raise ConnectionRefusedError("connection refused")

    driver, _ = make_driver(tmp_path, respond, Clock(), failed=lambda: True)
    driver.run_ids["k"] = RUN
    driver.unresolved.append("e2e-key")

    driver.cancel_open()  # never raises

    cleanup = evidence_file(driver)["cleanup"]
    assert cleanup["cancelled"] == []
    assert any("connection refused" in error for error in cleanup["errors"])
    assert cleanup["unresolved"] == ["e2e-key"]


def test_cancel_open_stops_at_its_cleanup_deadline(tmp_path: Path) -> None:
    clock = Clock()

    def respond(args: tuple[str, ...], timeout: int | None) -> subprocess.CompletedProcess[str]:
        clock.sleep(timeout or 0)  # every call hangs until its timeout
        raise subprocess.TimeoutExpired(["nemo"], timeout or 0)

    driver, nemo = make_driver(tmp_path, respond, clock, time_left=0)  # the test's own budget is spent
    driver.run_ids.update({"a": "run-a", "b": "run-b", "c": "run-c", "d": "run-d", "e": "run-e"})
    driver.unresolved.append("e2e-key")
    started = clock()

    driver.cancel_open()

    assert clock() - started <= CLEANUP
    assert nemo.calls  # it had its own deadline, not the spent budget
    assert evidence_file(driver)["cleanup"]["unresolved"] == ["e2e-key"]


def test_cli_and_sdk_timeouts_are_clamped_to_the_time_left(tmp_path: Path) -> None:
    timeouts: list[dict[str, float]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        timeouts.append(request.extensions["timeout"])
        return httpx.Response(404, json={"detail": "not found"})

    client = NemoClient(
        base_url="http://platform.test", http_client=httpx.Client(transport=httpx.MockTransport(handler))
    )
    driver, nemo = make_driver(tmp_path, lambda args, timeout: done("{}"), Clock(), time_left=10, client=client)

    driver.cli("evals", "runs", "list", cap=60)
    with pytest.raises(NemoClientError):
        JobsClient.from_client(driver.sdk(cap=30)).get_job(workspace="ws", name="j")

    assert nemo.timeouts == [10]
    assert timeouts and timeouts[0]["read"] == 10


def test_calls_fail_once_the_budget_is_spent(tmp_path: Path) -> None:
    driver, nemo = make_driver(tmp_path, lambda args, timeout: done(), Clock(), time_left=0)

    with pytest.raises(AssertionError, match=r"\[budget\]"):
        driver.cli("evals", "runs", "list")
    assert nemo.calls == []


def _rate_limited_client() -> NemoClient:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(429, headers={"Retry-After": "60"}, json={"detail": "slow down"})

    return NemoClient(
        base_url="http://platform.test",
        http_client=httpx.Client(transport=httpx.MockTransport(handler)),
        retry=PLATFORM_DEFAULT_RETRY_POLICY,
    )


def test_sdk_ignores_retry_after_and_stays_within_time_left(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    delays: list[float] = []
    monkeypatch.setattr(client_module, "sleep", delays.append)  # the client's own binding, not time.sleep
    client = _rate_limited_client()
    driver, _ = make_driver(tmp_path, lambda args, timeout: done(), Clock(), client=client)

    with pytest.raises(NemoClientError):
        JobsClient.from_client(driver.sdk()).get_job(workspace="ws", name="j")
    assert delays == [0.5, 1.0]  # the same 2 retries, without the 60 s waits

    delays.clear()
    with pytest.raises(NemoClientError):  # control: the e2e client's own policy waits 60 s twice
        JobsClient.from_client(client).get_job(workspace="ws", name="j")
    assert delays == [60.0, 60.0]


def test_evidence_record_merges_fields(tmp_path: Path) -> None:
    evidence = Evidence(tmp_path, invocation="inv")

    evidence.record("test_1", key="k", durations_s={"submit": 5})
    evidence.record("test_1", run_id=RUN, durations_s={"run": 9})
    evidence.record(workspace="ws")

    assert json.loads(evidence.path.read_text()) == {
        "invocation": "inv",
        "workspace": "ws",
        "test_1": {"key": "k", "run_id": RUN, "durations_s": {"submit": 5, "run": 9}},
    }


def test_failure_captures_diagnostics_before_cancel(tmp_path: Path) -> None:
    order: list[str] = []

    def respond(args: tuple[str, ...], timeout: int | None) -> subprocess.CompletedProcess[str]:
        order.append(f"nemo {args[2]}")
        return done({"run": {"run_id": RUN}})

    def kubectl(args: Sequence[str], timeout: float) -> subprocess.CompletedProcess[str]:
        order.append(f"kubectl {args[2]}")
        assert args[:2] == ["--context", "kind-e2e"]
        return done("pods\n")

    driver, _ = make_driver(
        tmp_path, respond, Clock(), failed=lambda: True, kube_context="kind-e2e", kube_namespace="ns", kubectl=kubectl
    )
    driver.run_ids["k"] = RUN

    driver.cancel_open()

    # The last kubectl call lists the namespace's pods, to save the controller's cycle lines.
    assert order == ["nemo status", "kubectl get", "kubectl describe", "kubectl get", "kubectl -n", "nemo cancel"]
    assert (tmp_path / "evidence" / f"taskset-runs-e2e-inv-{RUN}-status.json").is_file()
    assert (tmp_path / "evidence" / f"taskset-runs-e2e-inv-{RUN}-sandboxes.yaml").is_file()
    assert evidence_file(driver)["cleanup"]["diagnostics"] == "complete"


def test_passing_test_skips_diagnostics(tmp_path: Path) -> None:
    driver, nemo = make_driver(tmp_path, lambda args, timeout: done(), Clock(), kube_context="kind-e2e")
    driver.run_ids["k"] = RUN

    driver.cancel_open()

    assert nemo.commands() == [f"runs cancel {RUN}"]
    assert "diagnostics" not in evidence_file(driver)["cleanup"]


def test_slow_diagnostics_still_leave_time_to_cancel(tmp_path: Path) -> None:
    clock = Clock()

    def respond(args: tuple[str, ...], timeout: int | None) -> subprocess.CompletedProcess[str]:
        if args[2] == "status":  # hangs until its timeout
            clock.sleep(timeout or 0)
            raise subprocess.TimeoutExpired(["nemo"], timeout or 0)
        return done({"run_id": RUN})

    def kubectl(args: Sequence[str], timeout: float) -> subprocess.CompletedProcess[str]:
        clock.sleep(timeout)
        raise subprocess.TimeoutExpired(["kubectl"], timeout)

    driver, nemo = make_driver(tmp_path, respond, clock, failed=lambda: True, kube_context="kind-e2e", kubectl=kubectl)
    driver.run_ids["k"] = RUN
    started = clock()

    driver.cancel_open()

    assert nemo.commands()[-1] == f"runs cancel {RUN}"
    assert clock() - started <= CLEANUP
    cleanup = evidence_file(driver)["cleanup"]
    assert cleanup["diagnostics"] == "partial" and cleanup["cancelled"] == [RUN]


def test_wait_fails_with_the_last_state_after_its_cap(tmp_path: Path) -> None:
    status = status_body(phase="running", result_state="pending", task_phases=("registered", "registered"))
    driver, nemo = make_driver(tmp_path, lambda args, timeout: done(status), Clock())

    with pytest.raises(AssertionError, match=r"\[dispatch\] run run-0123456789abcdef still running after 60 s"):
        driver.wait("test_1", RUN, cap=60)
    assert 1 < len(nemo.calls) <= 13


def test_sampling_job_pods_keeps_the_pods_it_saw_after_their_job_is_deleted(tmp_path: Path) -> None:
    listings = [[pod_body("build-1", "j1")], [pod_body("build-1", "j1"), pod_body("task-1", "j2")]]
    sampled = threading.Event()

    def kubectl(args: Sequence[str], timeout: float) -> subprocess.CompletedProcess[str]:
        items = listings.pop(0) if listings else []
        if not listings:
            sampled.set()
        return subprocess.CompletedProcess(args, 0, json.dumps({"items": items}), "")

    driver, _ = make_driver(tmp_path, lambda *args: done(""), Clock(), kube_context="kind-e2e", kubectl=kubectl)

    with driver.sampling_job_pods(interval=0.01):
        assert sampled.wait(5)

    assert [pod.name for pod in driver.job_pods()] == ["build-1", "task-1"]  # later listings are empty


def test_sampling_job_pods_rides_out_a_failing_kubectl(tmp_path: Path) -> None:
    calls = threading.Event()

    def kubectl(args: Sequence[str], timeout: float) -> subprocess.CompletedProcess[str]:
        calls.set()
        return subprocess.CompletedProcess(args, 1, "", "connection refused")

    driver, _ = make_driver(tmp_path, lambda *args: done(""), Clock(), kube_context="kind-e2e", kubectl=kubectl)

    with driver.sampling_job_pods(interval=0.01):
        assert calls.wait(5)

    assert driver.seen_pods == {}


def test_sampling_job_pods_without_a_kube_context_does_nothing(tmp_path: Path) -> None:
    def kubectl(args: Sequence[str], timeout: float) -> subprocess.CompletedProcess[str]:
        raise AssertionError("no kubectl without a kube context")

    driver, _ = make_driver(tmp_path, lambda *args: done(""), Clock(), kubectl=kubectl)

    with driver.sampling_job_pods(interval=0.01):
        pass


def replies(*items: subprocess.CompletedProcess[str] | Exception) -> Respond:
    """Answers each call with the next item, raising it when it's an exception."""
    queue = list(items)

    def respond(args: tuple[str, ...], timeout: int | None) -> subprocess.CompletedProcess[str]:
        item = queue.pop(0)
        if isinstance(item, Exception):
            raise item
        return item

    return respond


def test_wait_rides_out_failed_polls_and_counts_them_afresh_after_a_good_one(tmp_path: Path) -> None:
    running = status_body(phase="running", result_state="pending", task_phases=("registered", "registered"))
    blip = done(returncode=1, stderr="502 Bad Gateway")
    hang = subprocess.TimeoutExpired(["nemo"], 30)
    driver, nemo = make_driver(
        tmp_path, replies(blip, hang, done(running), blip, done(""), done(status_body())), Clock()
    )

    assert driver.wait("test_1", RUN, cap=600).run.phase == "completed"
    assert len(nemo.calls) == 6


def test_wait_fails_on_the_third_failed_poll_in_a_row_with_the_last_error(tmp_path: Path) -> None:
    hang = subprocess.TimeoutExpired(["nemo"], 30)
    driver, nemo = make_driver(tmp_path, replies(hang, hang, done(returncode=1, stderr="502 Bad Gateway")), Clock())

    with pytest.raises(AssertionError, match=r"\[dispatch\] `runs status` failed 3 times in a row: .*502 Bad Gateway"):
        driver.wait("test_1", RUN, cap=600)
    assert len(nemo.calls) == 3


def test_wait_fails_at_once_on_a_status_that_does_not_match_the_model(tmp_path: Path) -> None:
    driver, nemo = make_driver(tmp_path, lambda args, timeout: done({**status_body(), "extra": 1}), Clock())

    with pytest.raises(AssertionError, match=r"\[dispatch\] `runs status --json` doesn't match StatusView"):
        driver.wait("test_1", RUN, cap=600)
    assert len(nemo.calls) == 1


def test_cli_json_tags_output_that_is_not_json_with_its_stage(tmp_path: Path) -> None:
    driver, _ = make_driver(tmp_path, lambda args, timeout: done(""), Clock())

    with pytest.raises(CliFailed, match=rf"\[dispatch\] `nemo evals runs status {RUN} --json` printed no JSON .*: ''"):
        driver.status(RUN)


# --- Checker inputs ----------------------------------------------------------------------------------------------
# Built as the CLI prints them, then parsed through the e2e's own boundary. A mutation edits the dict and parses again:
# never ``model_copy(update=...)``, which skips validation.

TASKS = ("solved", "unsolved")
FROZEN_TASKS = json.dumps({"tasks": [{"id": name} for name in TASKS], "trials": None}).encode()
STAMP = "2026-11-09T08:31:56Z"


def status_body(
    *,
    phase: str = "completed",
    result_state: str = "ready",
    task_phases: tuple[str, str] = ("succeeded", "succeeded"),
) -> dict[str, Any]:
    """``runs status --json`` of a run of the two tasks."""
    return {
        "run": {
            "run_id": RUN,
            "workspace": "ws",
            "taskset_ref": f"ws/taskset-e2e#{'c' * 64}",
            "frozen_tasks_digest": sha256(FROZEN_TASKS).hexdigest(),
            "phase": phase,
            "result_state": result_state,
            "accepted_at": STAMP,
            "timeout_seconds": 86400,
            "execution_deadline_at": "2026-11-10T08:32:10Z",
            "finalization_deadline_at": "2026-11-10T09:02:10Z",
            # The controller's final snapshot, written with the terminal phase.
            "progress": {
                "tasks": len(task_phases),
                "members": {phase: task_phases.count(phase) for phase in set(task_phases)},
                "queued": 0,
                "task_jobs": {},
                "changed_at": STAMP,
            },
        },
        "bundle": {"job": f"{RUN}-bundle-1", "attempt": 1, "status": "completed", "error": None},
        "tasks": [
            {
                "index": index,
                "name": f"taskset-e2e-{name}",
                "task": {
                    "task": f"task-{index}",
                    "task_index": index,
                    "phase": task_phase,
                    "job": f"{RUN}-task-{index}",
                    "job_status": "completed",
                },
                "state": task_phase,
            }
            for index, (name, task_phase) in enumerate(zip(TASKS, task_phases, strict=True))
        ],
    }


def _record(job: str, *, reward: float, format_ok: float, count: int = 1) -> dict[str, Any]:
    """A result record with the two Harbor scores."""
    return {
        "id": f"agent-eval-result-{job}",
        "name": job,
        "workspace": "ws",
        "job_id": job,
        "scores": {
            "scores": [
                {"name": REWARD, "count": count, "nan_count": 0, "mean": reward},
                {"name": FORMAT_OK, "count": count, "nan_count": 0, "mean": format_ok},
            ]
        },
        "bundle_ref": f"ws/{job}",
        "created_at": STAMP,
        "updated_at": STAMP,
    }


def results_body(*, rewards: Mapping[str, float] = EXPECTED_REWARDS) -> dict[str, Any]:
    """``runs results --json``: each task's record and the merged one."""
    status = status_body()
    tasks = [
        {**task, "result": _record(task["task"]["job"], reward=rewards[name], format_ok=1.0)}
        for task, name in zip(status["tasks"], TASKS, strict=True)
    ]
    merged = _record(RUN, reward=sum(rewards.values()) / len(rewards), format_ok=1.0, count=len(rewards))
    return {"run": status["run"], "tasks": tasks, "result": merged}


def _score(record: dict[str, Any], name: str) -> dict[str, Any]:
    return next(score for score in record["scores"]["scores"] if score["name"] == name)


def trial_rows() -> list[dict[str, Any]]:
    """``trials.jsonl``: one completed trial per task."""
    return [
        {"id": f"trial-{name}", "task_id": f"taskset-e2e/{name}", "status": "completed", "output": {"output_text": ""}}
        for name in TASKS
    ]


def score_rows() -> list[dict[str, Any]]:
    """``scores.jsonl``: each trial's Harbor reward row."""
    return [
        {
            "id": f"score-{name}",
            "run_id": RUN,
            "task_id": f"taskset-e2e/{name}",
            "trial_id": f"trial-{name}",
            "metric_type": "harbor_reward",
            "status": "completed",
            "outputs": [{"name": "reward", "value": EXPECTED_REWARDS[name]}, {"name": "format_ok", "value": 1.0}],
        }
        for name in TASKS
    ]


def write_bundle(
    directory: Path, *, trials: list[dict[str, Any]] | None = None, scores: list[dict[str, Any]] | None = None
) -> Path:
    """A downloaded ``agent-eval-results/``; its trials and score rows validated through the models first."""
    directory.mkdir(parents=True, exist_ok=True)
    for name in BUNDLE_FILES:
        (directory / name).write_text("")
    (directory / "frozen_tasks.json").write_bytes(FROZEN_TASKS)
    (directory / "run.json").write_text(json.dumps({"artifacts": {"frozen_tasks": "frozen_tasks.json"}}))
    _write_rows(directory / "trials.jsonl", [AgentEvalTrial.model_validate(row) for row in trials or trial_rows()])
    _write_rows(directory / "scores.jsonl", [AgentEvalTaskScore.model_validate(row) for row in scores or score_rows()])
    return directory


def _write_rows(path: Path, rows: Sequence[BaseModel]) -> None:
    path.write_text("".join(row.model_dump_json() + "\n" for row in rows))


def green_jobs() -> tuple[list[JobView], dict[str, int]]:
    """The Jobs API's view of the run's task Jobs: both completed, on their first attempt."""
    names = [f"{RUN}-task-{index}" for index in range(len(TASKS))]
    return [JobView(name=name, status="completed") for name in names], dict.fromkeys(names, 1)


def green_builds(build_id: str = "1") -> Snapshot:
    """Each task's newest image build: ready, with an image."""
    return {
        f"taskset-e2e-{name}": BuildView(
            id=build_id,
            job=f"task-image-build-{name}-{build_id}",
            status="ready",
            error=None,
            images=(f"registry.test/ws/harbor-env-{name}@sha256:{'a' * 64}",),
        )
        for name in TASKS
    }


# --- Boundary ----------------------------------------------------------------------------------------------------


def test_parse_status_reads_the_cli_output_without_state() -> None:
    status = parse_status(status_body())

    assert [task.task.job for task in status.tasks if task.task] == [f"{RUN}-task-0", f"{RUN}-task-1"]
    assert status.bundle is not None and status.bundle.status == "completed"


def test_parse_results_reads_the_cli_output_without_state() -> None:
    results = parse_results(results_body())

    assert [task.name for task in results.tasks] == ["taskset-e2e-solved", "taskset-e2e-unsolved"]
    assert results.result is not None


@pytest.mark.parametrize("where", ["top level", "run", "task", "task row", "bundle"])
def test_parse_status_rejects_an_unknown_key(where: str) -> None:
    body = status_body()
    target = {
        "top level": body,
        "run": body["run"],
        "task": body["tasks"][0],
        "task row": body["tasks"][0]["task"],
        "bundle": body["bundle"],
    }[where]
    target["surprise"] = 1
    with pytest.raises(AssertionError, match=r"\[dispatch\] `runs status --json` doesn't match StatusView"):
        parse_status(body)


def test_parse_status_rejects_a_missing_required_field() -> None:
    body = status_body()
    del body["run"]["phase"]
    with pytest.raises(AssertionError, match=r"(?s)\[dispatch\] .*run.phase.*Field required"):
        parse_status(body)


def test_parse_results_rejects_an_unknown_key_in_a_task() -> None:
    body = results_body()
    body["tasks"][0]["surprise"] = 1
    with pytest.raises(AssertionError, match=r"\[verifier\] `runs results --json` doesn't match TasksetRunResults"):
        parse_results(body)
    with pytest.raises(AssertionError, match=r"\[cancel\] `runs results --json`"):
        parse_results(body, "cancel")


def test_parse_results_ignores_an_unknown_key_in_a_result_record() -> None:
    """Pinned: the result record ignores extra keys, and no checker reads them. A change to that model shows here."""
    body = results_body()
    body["tasks"][0]["result"]["surprise"] = 1
    parse_results(body)


@pytest.mark.parametrize("trial_id", [None, ""], ids=["missing", "empty"])
def test_read_bundle_rejects_a_trial_without_an_id(tmp_path: Path, trial_id: str | None) -> None:
    bundle = write_bundle(tmp_path)
    rows = trial_rows()
    if trial_id is None:
        del rows[0]["id"]
    else:
        rows[0]["id"] = trial_id
    (bundle / "trials.jsonl").write_text("".join(json.dumps(row) + "\n" for row in rows))  # raw: the model refuses it
    with pytest.raises(AssertionError, match=r"\[bundle\] .* doesn't match the bundle models"):
        read_bundle(bundle)


def test_read_bundle_rejects_a_score_row_without_a_trial_id(tmp_path: Path) -> None:
    bundle = write_bundle(tmp_path)
    rows = score_rows()
    del rows[0]["trial_id"]
    (bundle / "scores.jsonl").write_text("".join(json.dumps(row) + "\n" for row in rows))
    with pytest.raises(AssertionError, match=r"\[bundle\] .* doesn't match the bundle models"):
        read_bundle(bundle)


def test_evidence_writes_models_and_views_as_json(tmp_path: Path) -> None:
    evidence = Evidence(tmp_path, invocation="inv")

    evidence.record("test_1", bundle_job=parse_status(status_body()).bundle, image_builds=green_builds())

    written = json.loads(evidence.path.read_text())["test_1"]
    assert written["bundle_job"] == {"job": f"{RUN}-bundle-1", "attempt": 1, "status": "completed"}
    assert written["image_builds"]["taskset-e2e-solved"]["id"] == "1"


# --- Checkers ----------------------------------------------------------------------------------------------------


def test_check_run_accepts_a_green_run() -> None:
    check_run(parse_status(status_body()))


def test_check_run_rejects_an_ended_run_without_its_final_progress() -> None:
    body = status_body()
    del body["run"]["progress"]
    with pytest.raises(AssertionError, match=r"\[progress\].*without a progress snapshot"):
        check_run(parse_status(body))


@pytest.mark.parametrize(
    "progress,message",
    [
        ({"members": {"succeeded": 1, "registered": 1}}, "final progress counts"),
        ({"tasks": 3}, "counts 3 tasks of 2"),
        ({"queued": 1}, "still shows 1 queued"),
        ({"task_jobs": {"active": 1}}, "still shows 0 queued tasks and task Jobs"),
        ({"changed_at": None}, "no changed_at"),
    ],
)
def test_check_run_rejects_progress_that_is_not_the_final_counts(progress: dict[str, Any], message: str) -> None:
    body = status_body()
    body["run"]["progress"].update(progress)
    with pytest.raises(AssertionError, match=rf"\[progress\].*{message}"):
        check_run(parse_status(body))


def test_save_controller_cycles_keeps_this_tests_cycles_and_only_their_figures(tmp_path: Path) -> None:
    """The controller's line lists every creator on the platform with the slots they hold, and its log reaches
    back before this test. The evidence keeps the cycle figures alone, from the test's own interval."""
    cycle = (
        "2026-12-04T20:55:01 INFO Taskset runs: task slots 2/50, queued tasks 0, open runs 3, oldest queued run "
        "waited -, held per creator {'user:someone-else@example.com': 7, 'service:evals': 2}, stuck Jobs 0, "
        "created 2, progress writes 1, progress behind 0, cycle 6.2s, Jobs timeouts 0, Jobs reads 4"
    )
    calls: list[list[str]] = []

    def kubectl(args: Sequence[str], timeout: float) -> subprocess.CompletedProcess[str]:
        calls.append(list(args))
        if "get" in args:
            return done("pod/nemo-helix-core-controller-abc\npod/nemo-helix-api-def\n")
        return done(f"starting\n{cycle}\nControl loop is healthy\n{cycle}\n")

    clock = Clock()
    driver, _ = make_driver(
        tmp_path, lambda args, timeout: done(), clock, kube_context="kind-e2e", kube_namespace="ns", kubectl=kubectl
    )
    clock.now += 90
    asked_at = datetime.now(UTC)

    assert driver.save_controller_cycles() == 2
    assert [call[4] for call in calls] == ["get", "logs"] and "pod/nemo-helix-core-controller-abc" in calls[1]
    # Nothing from before the test began, by a fixed time: a slow pod listing must not move the cutoff.
    since = next(arg for arg in calls[1] if arg.startswith("--since-time="))
    cutoff = datetime.strptime(since.removeprefix("--since-time="), "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=UTC)
    assert timedelta(seconds=90) <= asked_at - cutoff <= timedelta(seconds=93)
    assert "--tail=-1" not in calls[1] and not any(arg.startswith("--since=") for arg in calls[1])
    saved = (tmp_path / "evidence" / "taskset-runs-e2e-inv-controller-cycles.txt").read_text()
    figures = "created 2, progress writes 1, progress behind 0, cycle 6.2s"
    assert saved == f"{figures}\n{figures}\n"
    assert "someone-else" not in saved and "held per creator" not in saved and "open runs" not in saved


def test_save_controller_cycles_without_a_cluster_or_with_a_failing_kubectl_saves_nothing(tmp_path: Path) -> None:
    def broken(args: Sequence[str], timeout: float) -> subprocess.CompletedProcess[str]:
        raise OSError("kubectl is not installed")

    no_cluster, _ = make_driver(tmp_path, lambda args, timeout: done(), Clock())
    failing, _ = make_driver(
        tmp_path, lambda args, timeout: done(), Clock(), kube_context="kind-e2e", kube_namespace="ns", kubectl=broken
    )
    assert no_cluster.save_controller_cycles() == 0 and failing.save_controller_cycles() == 0


def test_check_run_rejects_a_failed_task() -> None:
    body = status_body()
    body["tasks"][1]["task"].update(phase="failed", error="job_failed")
    with pytest.raises(AssertionError, match=r"\[dispatch\].*failed"):
        check_run(parse_status(body))


def test_check_task_jobs_accepts_a_green_run() -> None:
    jobs, attempts = green_jobs()
    check_task_jobs(parse_status(status_body()), jobs, attempts)


def test_check_task_jobs_rejects_a_second_attempt() -> None:
    jobs, attempts = green_jobs()
    with pytest.raises(AssertionError, match=r"\[dispatch\].*2 attempts"):
        check_task_jobs(parse_status(status_body()), jobs, {**attempts, f"{RUN}-task-1": 2})


def test_check_task_jobs_rejects_disagreeing_apis() -> None:
    jobs, attempts = green_jobs()
    jobs = [jobs[0], JobView(name="run-other-task-9", status="completed")]
    with pytest.raises(AssertionError, match=r"\[dispatch\].*aren't the run's"):
        check_task_jobs(parse_status(status_body()), jobs, attempts)


def test_check_scores_accepts_a_green_run() -> None:
    assert check_scores(parse_results(results_body())) == {"solved": 1.0, "unsolved": 0.0}


def test_check_scores_rejects_flipped_reward() -> None:
    with pytest.raises(AssertionError, match=r"\[verifier\] unsolved: reward 1.0"):
        check_scores(parse_results(results_body(rewards={"solved": 1.0, "unsolved": 1.0})))


def test_check_scores_rejects_format_ok_zero() -> None:
    body = results_body()
    _score(body["tasks"][1]["result"], FORMAT_OK)["mean"] = 0.0
    with pytest.raises(AssertionError, match=r"\[verifier\] unsolved: format_ok 0.0"):
        check_scores(parse_results(body))


def test_check_scores_rejects_a_wrong_merged_mean() -> None:
    body = results_body()
    _score(body["result"], REWARD)["count"] = 1
    with pytest.raises(AssertionError, match=r"\[bundle\] merged reward"):
        check_scores(parse_results(body))


def test_check_bundle_accepts_a_green_bundle(tmp_path: Path) -> None:
    check_bundle(write_bundle(tmp_path), parse_results(results_body()))


@pytest.mark.parametrize(
    "name, contents, error",
    [("run.json", '{"artifacts": {}}', "wrong frozen tasks entry"), ("frozen_tasks.json", "{}", "digest mismatch")],
)
def test_check_bundle_rejects_invalid_snapshot(tmp_path: Path, name: str, contents: str, error: str) -> None:
    bundle = write_bundle(tmp_path)
    (bundle / name).write_text(contents)
    with pytest.raises(AssertionError, match=error):
        check_bundle(bundle, parse_results(results_body()))


def test_check_bundle_rejects_missing_scores_file(tmp_path: Path) -> None:
    bundle = write_bundle(tmp_path)
    (bundle / "scores.jsonl").unlink()
    with pytest.raises(AssertionError, match=r"\[bundle\].*scores.jsonl"):
        check_bundle(bundle, parse_results(results_body()))


def test_check_bundle_rejects_a_third_trial(tmp_path: Path) -> None:
    trials = [*trial_rows(), {"id": "t3", "task_id": "x", "status": "completed", "output": {}}]
    with pytest.raises(AssertionError, match=r"\[bundle\] expected 2 trials, got 3"):
        check_bundle(write_bundle(tmp_path, trials=trials), parse_results(results_body()))


def test_check_bundle_rejects_scores_that_differ_from_results(tmp_path: Path) -> None:
    body = results_body()
    _score(body["tasks"][1]["result"], REWARD)["mean"] = 0.5
    with pytest.raises(AssertionError, match=r"\[bundle\] scores.jsonl's \(reward, format_ok\) by task"):
        check_bundle(write_bundle(tmp_path), parse_results(body))


def test_check_bundle_rejects_rewards_swapped_between_tasks(tmp_path: Path) -> None:
    scores = score_rows()
    scores[0]["outputs"], scores[1]["outputs"] = scores[1]["outputs"], scores[0]["outputs"]
    with pytest.raises(AssertionError, match=r"\[bundle\] scores.jsonl's \(reward, format_ok\) by task"):
        check_bundle(write_bundle(tmp_path, scores=scores), parse_results(results_body()))


def test_check_bundle_rejects_a_score_row_of_another_trial(tmp_path: Path) -> None:
    scores = score_rows()
    scores[0]["trial_id"] = scores[1]["trial_id"]  # right task and outputs, wrong trial
    with pytest.raises(AssertionError, match=r"\[bundle\] score row .* which trials.jsonl doesn't have"):
        check_bundle(write_bundle(tmp_path, scores=scores), parse_results(results_body()))


def test_check_snapshot_accepts_green_builds() -> None:
    check_snapshot(green_builds(), fresh=True)
    check_snapshot_unchanged(green_builds(), green_builds())


def test_check_snapshot_rejects_a_reused_build_in_a_fresh_workspace() -> None:
    builds = green_builds(build_id="2")
    check_snapshot(builds, fresh=False)
    with pytest.raises(AssertionError, match=r"\[build\].*attempt 2"):
        check_snapshot(builds, fresh=True)


def test_check_snapshot_rejects_new_build_id() -> None:
    after = green_builds()
    after["taskset-e2e-unsolved"] = replace(after["taskset-e2e-unsolved"], id="2")
    with pytest.raises(AssertionError, match=r"\[reuse\] taskset-e2e-unsolved was rebuilt"):
        check_snapshot_unchanged(green_builds(), after)


def test_checkers_reject_empty_inputs(tmp_path: Path) -> None:
    status = status_body()
    status["tasks"] = []
    with pytest.raises(AssertionError, match=r"\[dispatch\]"):
        check_run(parse_status(status))
    with pytest.raises(AssertionError, match=r"\[dispatch\]"):
        check_task_jobs(parse_status(status), [], {})
    results = results_body()
    results["tasks"] = []
    with pytest.raises(AssertionError, match=r"\[verifier\]"):
        check_scores(parse_results(results))
    bundle = write_bundle(tmp_path)
    for name in ("trials.jsonl", "scores.jsonl"):
        (bundle / name).write_text("")
    with pytest.raises(AssertionError, match=r"\[bundle\] expected 2 trials, got 0"):
        check_bundle(bundle, parse_results(results))
    with pytest.raises(AssertionError, match=r"\[build\]"):
        check_snapshot({}, fresh=False)
    with pytest.raises(AssertionError, match=r"\[reuse\]"):
        check_snapshot_unchanged({}, {})


def test_wait_for_returns_once_done_and_fails_with_the_last_value(tmp_path: Path) -> None:
    clock = Clock()
    driver, _ = make_driver(tmp_path, lambda args, timeout: done(), clock)
    values = iter(["pending", "active"])

    assert driver.wait_for("cancel", "active", lambda: next(values), lambda v: v == "active", cap=60) == "active"
    with pytest.raises(AssertionError, match=r"\[cancel\] Job active didn't happen within 10 s; last: pending"):
        driver.wait_for("cancel", "Job active", lambda: "pending", lambda v: v == "active", cap=10)


def test_pause_refuses_to_outlive_the_budget(tmp_path: Path) -> None:
    clock = Clock()
    driver, _ = make_driver(tmp_path, lambda args, timeout: done(), clock, time_left=15)

    driver.pause(10)
    assert clock() == 1010
    with pytest.raises(AssertionError, match=r"\[budget\]"):
        driver.pause(10)


# --- Cancel-path checkers -------------------------------------------------------------------------------------------


def _queued_cancelled() -> dict[str, Any]:
    """``runs status --json`` of a one-task run cancelled while it waited for a slot."""
    body = status_body(phase="cancelled", result_state="none")
    body["run"]["progress"] = {
        "tasks": 1,
        "members": {"cancelled": 1},
        "queued": 0,
        "task_jobs": {},
        "changed_at": STAMP,
    }
    body["bundle"] = None
    body["tasks"] = [
        {
            "index": 0,
            "name": "taskset-cancel-quick",
            "task": {"task": "task-0", "task_index": 0, "phase": "cancelled"},
            "state": "cancelled",
        }
    ]
    return body


def _summary(*, tasks: int, trials: int) -> dict[str, Any]:
    return {"task_count": tasks, "trial_count": trials, "score_count": 2 * trials, "error_count": 0}


def _foreign_cancel() -> dict[str, Any]:
    """``runs results --json`` of a 2-task run whose task-0 Job was cancelled from outside."""

    def task(index: int, phase: str, error: str | None) -> dict[str, Any]:
        row = {"task": f"task-{index}", "task_index": index, "phase": phase, "job": f"{RUN}-task-{index}"}
        return {
            "index": index,
            "name": f"taskset-cancel-slow-{index + 1}",
            "task": row | ({"error": error} if error else {}),
            "state": phase,
        }

    survivor = task(1, "succeeded", None) | {
        "result": _record(f"{RUN}-task-1", reward=1.0, format_ok=1.0) | {"summary": _summary(tasks=1, trials=1)}
    }
    return {
        "run": status_body()["run"],
        "tasks": [task(0, "failed", "job_cancelled"), survivor],
        "result": _record(RUN, reward=1.0, format_ok=1.0) | {"summary": _summary(tasks=2, trials=1)},
    }


def test_check_cancelled_while_queued_accepts_a_cancel_before_any_job() -> None:
    check_cancelled_while_queued(parse_status(_queued_cancelled()), [])


def test_check_cancelled_while_queued_rejects_a_created_job() -> None:
    with pytest.raises(AssertionError, match=r"\[cancel\] a task Job was created"):
        check_cancelled_while_queued(
            parse_status(_queued_cancelled()), [JobView(name=f"{RUN}-task-0", status="cancelled")]
        )


def test_check_cancelled_while_queued_rejects_a_run_that_ran() -> None:
    status = _queued_cancelled()
    status["run"]["phase"] = "completed"
    with pytest.raises(AssertionError, match=r"\[cancel\] queued run is completed"):
        check_cancelled_while_queued(parse_status(status), [])


def test_check_foreign_job_cancel_accepts_one_failed_task() -> None:
    check_foreign_job_cancel(parse_results(_foreign_cancel()), f"{RUN}-task-0")


def test_check_foreign_job_cancel_rejects_a_cancelled_sibling() -> None:
    results = _foreign_cancel()
    results["tasks"][1]["task"].update(phase="cancelled", error="job_cancelled")
    with pytest.raises(AssertionError, match=rf"\[cancel\] task Job {RUN}-task-1 is cancelled"):
        check_foreign_job_cancel(parse_results(results), f"{RUN}-task-0")


def test_check_foreign_job_cancel_rejects_trials_from_the_cancelled_task() -> None:
    results = _foreign_cancel()
    results["result"]["summary"]["trial_count"] = 2
    with pytest.raises(AssertionError, match=r"\[cancel\] the run's result has \(tasks, trials, errors\) \(2, 2, 0\)"):
        check_foreign_job_cancel(parse_results(results), f"{RUN}-task-0")


def test_check_foreign_job_cancel_rejects_a_survivor_that_timed_out() -> None:
    results = _foreign_cancel()  # a timed-out oracle: the task still succeeds, its trial scores 0 with an error
    survivor = results["tasks"][1]["result"]
    survivor["scores"]["scores"][0]["mean"] = 0.0
    survivor["summary"]["error_count"] = 1
    with pytest.raises(AssertionError, match=r"\[cancel\] surviving task taskset-cancel-slow-2: reward 0.0 with 1"):
        check_foreign_job_cancel(parse_results(results), f"{RUN}-task-0")


def test_cancel_checkers_reject_empty_inputs() -> None:
    with pytest.raises(AssertionError, match=r"\[cancel\]"):
        check_cancelled_while_queued(parse_status(_queued_cancelled() | {"tasks": []}), [])
    with pytest.raises(AssertionError, match=r"\[cancel\]"):
        check_foreign_job_cancel(parse_results(_foreign_cancel() | {"tasks": []}), "j")


# --- Image-build failures and workload identity --------------------------------------------------------------------

_DENIED = "PermissionDeniedError: HTTP 403: Not allowed to read entities in workspace 'ws'"


#: When the fake image-build Jobs were created: after any test's ``since``, unless a test says otherwise.
NOW = "2999-01-01T00:00:00Z"
SINCE = datetime(2026, 1, 1, tzinfo=UTC)


def job_body(name: str, status: str, job_id: str, created_at: str = NOW) -> dict[str, Any]:
    return {
        "created_at": created_at,
        "id": job_id,
        "attempt_id": f"{job_id}-a1",
        "name": name,
        "workspace": "ws",
        "source": "nemo-evals.task-image-build",
        "platform_spec": {"steps": [{"name": "build", "executor": {"provider": "cpu", "container": {"image": "x"}}}]},
        "fileset": "fs-1",
        "status": status,
    }


SUBMITTER = "nemo-user@example.com"


def pod_body(
    name: str,
    job: str,
    *,
    service_account: str = WORKLOAD_SERVICE_ACCOUNT,
    token: bool = True,
    principal: dict[str, Any] | str | None = None,
) -> dict:
    env = [{"name": "NHX_WORKLOAD_IDENTITY_TOKEN_FILE", "value": "/var/run/token"}] if token else []
    if principal is not None:
        value = principal if isinstance(principal, str) else json.dumps(principal)
        env.append({"name": "NHX_PRINCIPAL", "value": value})
    return {
        "metadata": {"namespace": "nemo", "name": name, "labels": {"nhx.nvidia.com/job_id": job}},
        "spec": {"serviceAccountName": service_account, "containers": [{"name": "main", "env": env}]},
        "status": {"phase": "Failed"},
    }


def job_kubectl(*pods: dict[str, Any], log: str = "") -> Callable[[Sequence[str], float], subprocess.CompletedProcess]:
    def kubectl(args: Sequence[str], timeout: float) -> subprocess.CompletedProcess[str]:
        if "logs" in args:
            return subprocess.CompletedProcess(args, 0, log, "")
        return subprocess.CompletedProcess(args, 0, json.dumps({"items": list(pods)}), "")

    return kubectl


#: The image-build Job's log line in NVBug 7083853, as the Job's JSON logger writes it.
DENIED_LOG = json.dumps({"level": "error", "exception": f"Traceback (most recent call last):\n  ...\n{_DENIED}\n"})


def test_parse_job_pods_reads_who_each_pod_runs_as() -> None:
    pods = parse_job_pods(
        {"items": [pod_body("p1", "job-1"), pod_body("p2", "job-2", service_account="default", token=False)]}
    )

    assert pods == [
        JobPod("nemo", "p1", "job-1", "Failed", WORKLOAD_SERVICE_ACCOUNT, True),
        JobPod("nemo", "p2", "job-2", "Failed", "default", False),
    ]


def test_last_exception_finds_the_last_error_in_a_json_log() -> None:
    assert last_exception("starting\n" + DENIED_LOG) == _DENIED
    assert last_exception("all good\n") is None


PUBLISHED = "Published taskset ws/ts#abc (1 tasks)\n"


@pytest.mark.parametrize("path", ["timeout", "exit"])
def test_submit_fails_with_the_failed_image_builds_cause(
    tmp_path: Path, path: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    def respond(args: tuple[str, ...], timeout: int | None) -> subprocess.CompletedProcess[str]:
        if path == "timeout":
            raise subprocess.TimeoutExpired(["nemo"], timeout or 0, output=PUBLISHED.encode(), stderr=b"")
        return done(PUBLISHED, returncode=1, stderr="Image build failed")

    driver, _ = make_driver(
        tmp_path,
        respond,
        Clock(),
        client=jobs_api(job_body("task-image-build-abc-1", "error", "job-1"), job_body("other", "completed", "job-2")),
        kube_context="kind-e2e",
        kubectl=job_kubectl(pod_body("p1", "job-1"), log=DENIED_LOG),
    )
    monkeypatch.setattr(
        driver, "taskset_builds", lambda ref: {"task-image-build-abc-1"} if ref == "ws/ts#abc" else set()
    )

    with pytest.raises(
        AssertionError, match=r"^\[image-build\] task-image-build-abc-1: PermissionDeniedError: HTTP 403"
    ):
        driver.submit("test_1", "--harbor-dir", "d", cap=240)

    test_1 = evidence_file(driver)["test_1"]
    assert test_1["image_build_failures"] == [
        {"job": "task-image-build-abc-1", "status": "error", "error": _DENIED, "pods": ["p1"]}
    ]
    assert test_1["job_pods"][0]["service_account"] == WORKLOAD_SERVICE_ACCOUNT


@pytest.mark.parametrize("stdout", [PUBLISHED, ""])
def test_submit_keeps_its_own_error_when_the_failed_build_is_not_its_own(
    tmp_path: Path, stdout: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Another submission's failed build, or none known (no taskset printed, as with --taskset), leaves the error."""

    def respond(args: tuple[str, ...], timeout: int | None) -> subprocess.CompletedProcess[str]:
        return done(stdout, returncode=1, stderr="Image build failed")

    driver, _ = make_driver(
        tmp_path, respond, Clock(), client=jobs_api(job_body("task-image-build-other-1", "error", "job-9"))
    )
    monkeypatch.setattr(driver, "taskset_builds", lambda ref: {"task-image-build-abc-1"} if ref else set())

    with pytest.raises(AssertionError, match=r"^\[submit\] `runs submit` exited 1 without a run ID"):
        driver.submit("test_1", "--harbor-dir", "d", cap=240)
    assert "image_build_failures" not in evidence_file(driver)["test_1"]


def build_view(job: str | None, created_at: datetime | None, id: str = "b") -> BuildView:
    return BuildView(id=id, job=job, status="ready", error=None, images=(), created_at=created_at)


def test_snapshot_follows_the_default_platform_build_the_cli_follows(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A newer build for another platform of the same revision must not stand in for the one submit waits on."""

    def build(job: str, platform: str | None) -> SimpleNamespace:
        return SimpleNamespace(
            id=job, job=job, status="ready", error=None, images=[], created_at=SINCE, platform=platform
        )

    newest_first = [build("arm-build", "linux/arm64"), build("default-build", None)]
    evaluator = SimpleNamespace(
        tasksets=SimpleNamespace(retrieve=lambda *a, **k: SimpleNamespace(tasks=[SimpleNamespace(root="ws/t1#r1")])),
        tasks=SimpleNamespace(list_image_builds=lambda *a, **k: SimpleNamespace(data=newest_first)),
    )
    monkeypatch.setattr(driver_module, "Evaluator", SimpleNamespace(from_client=lambda client: evaluator))
    driver, _ = make_driver(tmp_path, lambda *args: done(""), Clock())

    assert {task: view.job for task, view in driver.snapshot("ws/ts#abc").items()} == {"t1": "default-build"}


def test_build_jobs_keeps_every_attempt_a_submit_started_and_exempts_cache_hits() -> None:
    attempts = {
        "retried": [build_view("build-2", SINCE), build_view("build-1", SINCE)],
        "skewed": [build_view("build-skewed", SINCE - timedelta(seconds=5))],
        "cached": [build_view("build-old", SINCE - timedelta(hours=1))],
        "undated": [build_view("build-undated", None)],
        "jobless": [build_view(None, SINCE)],
    }

    assert build_jobs(attempts, SINCE) == {"build-2", "build-1", "build-skewed"}
    # A workspace made for the test: every attempt is the submit's.
    assert build_jobs(attempts) == {"build-2", "build-1", "build-skewed", "build-old", "build-undated"}


def test_build_jobs_ends_each_tasks_attempts_at_the_build_the_submit_followed() -> None:
    """Someone else's rebuild after the submit isn't the submit's; the retries before its build are."""
    attempts = {
        "t1": [
            build_view("rebuild-3", SINCE, id="3"),
            build_view("ready-2", SINCE, id="2"),
            build_view("failed-1", SINCE, id="1"),
        ],
        "t2": [build_view("only-1", SINCE, id="9")],
    }
    upto = {"t1": build_view("ready-2", SINCE, id="2")}

    assert build_jobs(attempts, SINCE, upto=upto) == {"ready-2", "failed-1", "only-1"}


def image_build(job: str, status: str, platform: str | None = None) -> SimpleNamespace:
    """An ``ImageBuild`` as ``list_image_builds`` returns it."""
    return SimpleNamespace(id=job, job=job, status=status, error=None, images=[], created_at=SINCE, platform=platform)


def fake_builds(monkeypatch: pytest.MonkeyPatch, newest_first: Mapping[str, list[SimpleNamespace]]) -> None:
    """An Evaluator whose taskset has one task per key of ``newest_first`` (``ws/<task>#r``), each listing those
    builds."""
    evaluator = SimpleNamespace(
        tasksets=SimpleNamespace(
            retrieve=lambda *a, **k: SimpleNamespace(tasks=[SimpleNamespace(root=f"ws/{t}#r") for t in newest_first])
        ),
        tasks=SimpleNamespace(list_image_builds=lambda name, **k: SimpleNamespace(data=newest_first[name])),
    )
    monkeypatch.setattr(driver_module, "Evaluator", SimpleNamespace(from_client=lambda client: evaluator))


def test_taskset_builds_blames_only_the_default_platform_attempts_of_builds_not_ready(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A retry that's ready clears its task's failed attempts, and another platform's attempt shares the numbering."""
    fake_builds(
        monkeypatch,
        {
            "recovered": [image_build("rec-2", "ready"), image_build("rec-1", "failed")],
            "retrying": [
                image_build("ret-3", "building"),
                image_build("ret-2", "failed", platform="linux/arm64"),
                image_build("ret-1", "failed"),
            ],
        },
    )
    driver, _ = make_driver(tmp_path, lambda *args: done(""), Clock())

    assert driver.taskset_builds("ws/ts#abc") == {"ret-3", "ret-1"}
    assert {task: [b.job for b in builds] for task, builds in driver.build_attempts("ws/ts#abc").items()} == {
        "recovered": ["rec-2", "rec-1"],
        "retrying": ["ret-3", "ret-1"],
    }


def test_submit_keeps_its_own_error_once_a_failed_build_recovered(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A failed first build, a ready retry, then a failed submit: the submit's error stands."""

    def respond(args: tuple[str, ...], timeout: int | None) -> subprocess.CompletedProcess[str]:
        return done(PUBLISHED, returncode=1, stderr="HTTP 503: Service Unavailable")

    driver, _ = make_driver(
        tmp_path, respond, Clock(), client=jobs_api(job_body("task-image-build-abc-1", "error", "job-1"))
    )
    fake_builds(
        monkeypatch,
        {"t1": [image_build("task-image-build-abc-2", "ready"), image_build("task-image-build-abc-1", "failed")]},
    )

    with pytest.raises(AssertionError, match=r"^\[submit\] `runs submit` exited 1 without a run ID: HTTP 503"):
        driver.submit("test_1", "--harbor-dir", "d", cap=240)
    assert "image_build_failures" not in evidence_file(driver)["test_1"]


def test_submit_timeout_without_a_failed_build_raises_the_timeout(tmp_path: Path) -> None:
    def respond(args: tuple[str, ...], timeout: int | None) -> subprocess.CompletedProcess[str]:
        raise subprocess.TimeoutExpired(["nemo"], timeout or 0, output=b"", stderr=b"")

    driver, _ = make_driver(
        tmp_path, respond, Clock(), client=jobs_api(job_body("task-image-build-abc-1", "active", "j"))
    )
    with pytest.raises(subprocess.TimeoutExpired):
        driver.submit("test_1", "--harbor-dir", "d", cap=240)
    assert "image_build_failures" not in evidence_file(driver)["test_1"]


def test_build_failure_never_masks_the_failure_it_explains(tmp_path: Path) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("gateway down")

    client = NemoClient(
        base_url="http://platform.test", http_client=httpx.Client(transport=httpx.MockTransport(handler))
    )
    driver, _ = make_driver(tmp_path, lambda args, timeout: done(), Clock(), client=client)

    assert driver.build_failure("test_1", SINCE, {"task-image-build-abc-1"}) is None
    assert "gateway down" in evidence_file(driver)["test_1"]["image_build_failures_error"]


def test_build_failure_without_a_kube_context_uses_the_jobs_error_details(tmp_path: Path) -> None:
    job = {**job_body("task-image-build-abc-1", "error", "j"), "error_details": {"message": "exit code 1"}}
    driver, _ = make_driver(tmp_path, lambda args, timeout: done(), Clock(), client=jobs_api(job))

    assert (
        driver.build_failure("build", SINCE, {"task-image-build-abc-1"})
        == "[image-build] task-image-build-abc-1: {'message': 'exit code 1'}"
    )


def test_build_failure_names_an_earlier_failed_attempt_of_a_retrying_build(tmp_path: Path) -> None:
    """The taskset's newest build can be a later attempt still running; its failed attempts are named, but not
    another platform's attempt of the same revision or another task's build."""
    jobs = jobs_api(
        job_body("task-image-build-0123456789abcdef-1", "error", "j1"),
        job_body("task-image-build-0123456789abcdef-2", "error", "j2"),
        job_body("task-image-build-0123456789abcdef-3", "active", "j3"),
        job_body("task-image-build-0123456789abcdef-4", "error", "j4"),  # another platform's attempt
        job_body("task-image-build-fedcba9876543210-1", "error", "j9"),  # another task's build: not this call's
    )
    driver, _ = make_driver(
        tmp_path,
        lambda args, timeout: done(),
        Clock(),
        client=jobs,
        kube_context="kind-e2e",
        kubectl=job_kubectl(pod_body("p1", "task-image-build-0123456789abcdef-1"), log=DENIED_LOG),
    )

    attempts = {f"task-image-build-0123456789abcdef-{n}" for n in (1, 2, 3)}
    failure = driver.build_failure("build", SINCE, attempts)

    assert failure is not None and failure.startswith("[image-build] task-image-build-0123456789abcdef-")
    jobs_named = [f["job"] for f in evidence_file(driver)["build"]["image_build_failures"]]
    assert jobs_named == ["task-image-build-0123456789abcdef-1", "task-image-build-0123456789abcdef-2"]


def test_build_failure_ignores_a_failed_build_from_before_the_call(tmp_path: Path) -> None:
    """A reused workspace keeps older failed builds; they must not stand in for this call's failure."""
    old = job_body("task-image-build-old-1", "error", "j", created_at="2025-12-31T23:00:00Z")
    driver, _ = make_driver(tmp_path, lambda args, timeout: done(), Clock(), client=jobs_api(old))

    assert driver.build_failure("build", SINCE, {"task-image-build-old-1"}) is None
    assert "build" not in driver.evidence.data


def test_build_failure_accepts_a_job_at_the_clock_skew_limit(tmp_path: Path) -> None:
    expired = job_body("task-image-build-old", "error", "old", created_at="2025-12-31T23:59:54Z")
    # The Jobs API can send a UTC timestamp without the offset.
    recent = job_body("task-image-build-new", "error", "new", created_at="2025-12-31T23:59:55")
    driver, _ = make_driver(tmp_path, lambda args, timeout: done(), Clock(), client=jobs_api(expired, recent))

    failure = driver.build_failure("build", SINCE, {"task-image-build-old", "task-image-build-new"})
    assert failure is not None and failure.startswith("[image-build] task-image-build-new: ")
    assert [failure["job"] for failure in evidence_file(driver)["build"]["image_build_failures"]] == [
        "task-image-build-new"
    ]


def test_build_failure_attributes_pod_logs_to_their_own_jobs(tmp_path: Path) -> None:
    pods = [
        pod_body("unrelated", "another-job"),
        pod_body("second", "task-image-build-second"),  # the label may carry the job name
        pod_body("first", "id-1"),
    ]
    logs = {"first": "BuildError: first failed", "second": "BuildError: second failed"}

    def kubectl(args: Sequence[str], timeout: float) -> subprocess.CompletedProcess[str]:
        if "logs" in args:
            assert args[args.index("-n") + 1] == "nemo"
            return done(logs[args[args.index("-n") + 2]])
        assert "--context" in args and args[args.index("--context") + 1] == "kind-e2e"
        assert "-A" in args
        assert (
            args[args.index("-l") + 1] == "nhx.nvidia.com/job_workspace_id=ws,nhx.nvidia.com/job_type!=storage-cleanup"
        )
        return done({"items": pods})

    driver, _ = make_driver(
        tmp_path,
        lambda args, timeout: done(),
        Clock(),
        client=jobs_api(
            job_body("task-image-build-first", "error", "id-1"),
            job_body("task-image-build-second", "error", "id-2"),
        ),
        kube_context="kind-e2e",
        kubectl=kubectl,
    )

    builds = {"task-image-build-first", "task-image-build-second"}
    assert (
        driver.build_failure("build", SINCE, builds) == "[image-build] task-image-build-first: BuildError: first failed"
    )
    assert evidence_file(driver)["build"]["image_build_failures"] == [
        {"job": "task-image-build-first", "status": "error", "error": logs["first"], "pods": ["first"]},
        {"job": "task-image-build-second", "status": "error", "error": logs["second"], "pods": ["second"]},
    ]


def test_job_pods_leaves_out_storage_cleanup_pods(tmp_path: Path) -> None:
    calls: list[Sequence[str]] = []

    def kubectl(args: Sequence[str], timeout: float) -> subprocess.CompletedProcess[str]:
        calls.append(args)
        return subprocess.CompletedProcess(args, 0, json.dumps({"items": [pod_body("p1", "j1")]}), "")

    driver, _ = make_driver(tmp_path, lambda *args: done(""), Clock(), kube_context="kind-e2e", kubectl=kubectl)

    assert [pod.name for pod in driver.job_pods()] == ["p1"]
    selector = calls[0][list(calls[0]).index("-l") + 1]
    assert selector == f"nhx.nvidia.com/job_workspace_id={driver.workspace},nhx.nvidia.com/job_type!=storage-cleanup"


def test_check_workload_identity_passes_when_every_pod_runs_as_the_job_service_account() -> None:
    pods = parse_job_pods({"items": [pod_body("p1", "j1"), pod_body("p2", "j2")]})

    check_workload_identity(pods, exchange=True, jobs={"j1", "j2"})


def test_check_workload_identity_checks_only_the_runs_own_jobs() -> None:
    # The builder's own step Jobs run as their own ServiceAccounts.
    builder = pod_body("fetch", "build-step", service_account="nhx-build-fetch", token=False)
    pods = parse_job_pods({"items": [pod_body("p1", "j1"), builder]})

    check_workload_identity(pods, exchange=True, jobs={"j1"})


@pytest.mark.parametrize("exchange", [True, False])
def test_check_workload_identity_fails_on_a_job_with_no_pod_seen(exchange: bool) -> None:
    pods = parse_job_pods({"items": [pod_body("p1", "j1", token=exchange)]})

    with pytest.raises(AssertionError, match=r"no pod seen for Jobs \['j2'\]"):
        check_workload_identity(pods, exchange=exchange, jobs={"j1", "j2"}, submitter=SUBMITTER)
    with pytest.raises(AssertionError, match="no Jobs to check"):
        check_workload_identity(pods, exchange=exchange, jobs=set(), submitter=SUBMITTER)


@pytest.mark.parametrize(
    ("pods", "message"),
    [
        ([pod_body("p1", "j1", service_account="default")], "ServiceAccount 'default'"),
        ([pod_body("p1", "j1", token=False)], "workload token missing"),
        ([pod_body("p1", "j1"), pod_body("p2", "j1", token=False)], "p2 ran as .*workload token missing"),
        ([pod_body("p1", "j1", principal={"id": SUBMITTER})], f"NHX_PRINCIPAL set to '{SUBMITTER}'"),
        # Present but empty still means the Job got the submitter's identity path, not the workload token's.
        ([pod_body("p1", "j1", principal={})], "NHX_PRINCIPAL set to None"),
        ([pod_body("p1", "j1", principal="null")], "NHX_PRINCIPAL set to '<unreadable>'"),
    ],
)
def test_check_workload_identity_fails_on_a_pod_acting_as_the_submitter(pods: list[dict], message: str) -> None:
    with pytest.raises(AssertionError, match=message):
        check_workload_identity(parse_job_pods({"items": pods}), exchange=True, jobs={"j1"})


def as_principal(name: str, job: str, principal_id: str = SUBMITTER, **principal: Any) -> dict:
    return pod_body(name, job, token=False, principal={"id": principal_id, **principal})


def for_submitter(name: str, job: str, **principal: Any) -> dict:
    """A pod the evals API or run controller created for the submitter."""
    return as_principal(name, job, "service:evals", on_behalf_of=SUBMITTER, **principal)


def test_check_workload_identity_without_exchange_passes_for_direct_and_delegated_jobs() -> None:
    pods = parse_job_pods({"items": [as_principal("build", "j1"), for_submitter("task", "j2")]})

    check_workload_identity(pods, exchange=False, jobs={"j1", "j2"}, submitter=SUBMITTER)


@pytest.mark.parametrize(
    ("pod", "message"),
    [
        (pod_body("p1", "j1", principal={"id": SUBMITTER}), r"p1 \(Job j1, workload token mounted"),
        (pod_body("p1", "j1", token=False), r"principal None"),
        (as_principal("p1", "j1", "admin@example.com"), r"principal 'admin@example.com'"),
        # A matching email doesn't stand in for the ID.
        (as_principal("p1", "j1", "someone-else", email=SUBMITTER), r"principal 'someone-else'"),
        (as_principal("p1", "j1", on_behalf_of="someone-else"), r"on behalf of 'someone-else'"),
        (as_principal("p1", "j1", "service:other", on_behalf_of=SUBMITTER), r"principal 'service:other'"),
        (as_principal("p1", "j1", "service:evals", on_behalf_of="admin"), r"on behalf of 'admin'"),
        (pod_body("p1", "j1", token=False, principal="not json"), r"principal '<unreadable>'"),
    ],
)
def test_check_workload_identity_without_exchange_fails_on_a_pod_not_acting_for_the_submitter(
    pod: dict, message: str
) -> None:
    with pytest.raises(AssertionError, match=message):
        check_workload_identity(parse_job_pods({"items": [pod]}), exchange=False, jobs={"j1"}, submitter=SUBMITTER)


def test_bundle_jobs_names_every_bundle_attempt_that_exists(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    driver, _ = make_driver(tmp_path, lambda *args: done(""), Clock())
    # The controller moved on from bundle-2, whose create left the name unreadable, and from bundle-3, saved
    # without its first step.
    statuses = {"run-1-bundle-1": "error", "run-1-bundle-3": "created"}
    monkeypatch.setattr(driver, "job_status", statuses.get)

    bundle = BundleJob(job="run-1-bundle-4", attempt=4, status="completed")
    assert driver.bundle_jobs("run-1", bundle) == {"run-1-bundle-1", "run-1-bundle-4"}
    assert driver.bundle_jobs("run-1", None) == set()


def test_check_workload_identity_requires_every_earlier_attempt() -> None:
    """A retry that succeeded must not hide an earlier attempt: one that ran as someone else, or one never seen."""
    attempts = {"t1": [build_view("build-2", SINCE), build_view("build-1", SINCE)]}
    jobs = build_jobs(attempts) | {"run-1-bundle-1", "run-1-bundle-2"}
    good = [as_principal("b2", "build-2"), for_submitter("bundle", "run-1-bundle-2")]

    wrong_build = [*good, as_principal("b1", "build-1", "admin"), for_submitter("bundle-1", "run-1-bundle-1")]
    with pytest.raises(AssertionError, match=r"b1 \(Job build-1, .*principal 'admin'"):
        check_workload_identity(parse_job_pods({"items": wrong_build}), exchange=False, jobs=jobs, submitter=SUBMITTER)
    unseen_bundle = [*good, as_principal("b1", "build-1")]
    with pytest.raises(AssertionError, match=r"no pod seen for Jobs \['run-1-bundle-1'\]"):
        check_workload_identity(
            parse_job_pods({"items": unseen_bundle}), exchange=False, jobs=jobs, submitter=SUBMITTER
        )


def test_check_workload_identity_without_exchange_needs_the_submitter() -> None:
    with pytest.raises(AssertionError, match="needs the submitter"):
        check_workload_identity(parse_job_pods({"items": [as_principal("p1", "j1")]}), exchange=False, jobs={"j1"})


def test_parse_job_pods_reads_the_principal_id_and_whom_it_acts_for() -> None:
    (pod,) = parse_job_pods({"items": [for_submitter("p1", "j1", email="svc@example.com")]})

    assert (pod.principal_id, pod.on_behalf_of, pod.has_principal) == ("service:evals", SUBMITTER, True)


def unsigned_jwt(claims: dict[str, Any]) -> str:
    def part(value: dict[str, Any]) -> str:
        return base64.urlsafe_b64encode(json.dumps(value).encode()).decode().rstrip("=")

    return f"{part({'alg': 'none'})}.{part(claims)}."


def test_token_subject_reads_the_subject_not_the_email() -> None:
    assert token_subject(unsigned_jwt({"sub": "abc", "email": SUBMITTER})) == "abc"


@pytest.mark.parametrize(
    "token", ["opaque-token", unsigned_jwt({"aud": "x"}), unsigned_jwt({"email": SUBMITTER}), "a.bm90IGpzb24.c"]
)
def test_token_subject_rejects_a_token_without_a_subject(token: str) -> None:
    with pytest.raises(ValueError):
        token_subject(token)


def test_check_workload_discovery() -> None:
    check_workload_discovery(
        NHXOIDCConfig(
            auth_enabled=True,
            workload_token_exchange_enabled=True,
            workload_client_id="nemo-helix-workload",
            workload_token_endpoint="https://idp/token",
        ),
        exchange=True,
    )
    with pytest.raises(AssertionError, match=r"\[identity\] workload token exchange is off"):
        check_workload_discovery(NHXOIDCConfig(auth_enabled=True), exchange=True)


def test_check_workload_discovery_without_exchange() -> None:
    check_workload_discovery(NHXOIDCConfig(auth_enabled=True), exchange=False)
    with pytest.raises(AssertionError, match="expected auth on and workload token exchange off"):
        check_workload_discovery(NHXOIDCConfig(auth_enabled=True, workload_token_exchange_enabled=True), exchange=False)
    with pytest.raises(AssertionError, match="expected auth on"):
        check_workload_discovery(NHXOIDCConfig(auth_enabled=False), exchange=False)


@pytest.mark.parametrize(("endpoint", "client_id"), [(None, "workload"), ("https://idp/token", None)])
def test_check_workload_discovery_rejects_incomplete_exchange_config(
    endpoint: str | None, client_id: str | None
) -> None:
    config = NHXOIDCConfig(
        auth_enabled=True,
        workload_token_exchange_enabled=True,
        workload_token_endpoint=endpoint,
        workload_client_id=client_id,
    )

    with pytest.raises(AssertionError, match=r"^\[identity\] discovery has no workload token endpoint or client"):
        check_workload_discovery(config, exchange=True)
