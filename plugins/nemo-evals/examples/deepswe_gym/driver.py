# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""One-shot submission, bounded observation and private result interpretation."""

from __future__ import annotations

import math
import re
import time
from dataclasses import dataclass

from nemo_helix_plugin.client.errors import (
    NemoHTTPError,
    NemoResponseValidationError,
    NemoTransportError,
    NotFoundError,
)
from nemo_helix_plugin.client.types import RetryPolicy
from nemo_helix_plugin.jobs.client import JobsClient

from .deepswe import DeadlineBudget
from .submit import WORKSPACE

TERMINAL = {"completed", "error", "cancelled"}
TRANSIENT = (NemoTransportError, NemoResponseValidationError, ConnectionError, TimeoutError)


@dataclass(frozen=True)
class Timing:
    slot_at: int
    started_at: int
    claim_time: int
    start_not_after: int
    latest_start_at: int
    deadline_at: int
    release_not_before: int
    driver_deadline_at: int
    driver_active_s: int
    terminal_by: int
    report_by: int

    @classmethod
    def create(
        cls,
        *,
        slot_at,
        started_at,
        claim_time,
        startup_s,
        clock_skew_s,
        termination_grace_s,
        preclaim_s,
        driver_termination_allowance_s,
        recovery_s,
        budget=DeadlineBudget(),
    ):
        if (
            not slot_at <= started_at <= claim_time <= started_at + preclaim_s
            or min(startup_s, preclaim_s, driver_termination_allowance_s, recovery_s, budget.sandbox_create_timeout_s)
            <= 0
            or min(clock_skew_s, termination_grace_s) < 0
        ):
            raise ValueError("Invalid run timing")
        cutoff = claim_time + startup_s
        latest = cutoff + clock_skew_s
        deadline = latest + budget.step_ttl_s + termination_grace_s
        release = deadline + budget.cleanup_bound_s
        finish = release + 600
        active = preclaim_s + finish - claim_time
        terminal_by = started_at + active + driver_termination_allowance_s
        report_by = slot_at + 72 * 3600
        if max(finish, terminal_by) + recovery_s > report_by:
            raise ValueError("Recovery does not fit within the reporting window")
        return cls(
            slot_at, started_at, claim_time, cutoff, latest, deadline, release, finish, active, terminal_by, report_by
        )

    @property
    def pytest_timeout_s(self):
        return math.ceil(max((self.terminal_by - self.slot_at) / 0.8, self.driver_deadline_at - self.slot_at))


class NotSubmitted(RuntimeError):
    """The original submitter knows it skipped the POST."""


class SubmissionUnknown(RuntimeError):
    """Keep the claim and original cleanup bound even when no parent was visible."""


class TransitionError(RuntimeError):
    """The expected successor or terminal parent was not published."""


def anchored_clock():
    offset = time.time() - time.monotonic()
    return lambda: offset + time.monotonic()


def validate_run_id(run_id):
    if not re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,48}[a-z0-9])?", run_id):
        raise ValueError("Expected a short DNS-compatible run ID")


class Run:
    """Observe the same original attempt in the submitter and in a recovering process."""

    def __init__(
        self,
        run_id,
        timing,
        read,
        steps,
        *,
        clock=None,
        sleep=time.sleep,
        job_id=None,
        attempt_id=None,
        observe_until=None,
    ):
        validate_run_id(run_id)
        self.run_id = run_id
        self.name = f"deepswe-{run_id}"
        self.times = timing
        self.clock = clock or anchored_clock()
        self.sleep = sleep
        self.read = read
        self.steps = steps
        self.job_id = job_id
        self.attempt_id = attempt_id
        self.until = timing.deadline_at
        if observe_until is not None:
            # An overdue report can still read and cancel. wait() enforces the original work deadline.
            self.until = max(self.clock() + 3600, min(observe_until, timing.report_by))
        self.submitted = False
        self.last_read = -math.inf

    @classmethod
    def from_client(cls, client, run_id, timing, **kwargs):
        if client.require_workspace(None) != WORKSPACE:
            raise ValueError("Expected dedicated DeepSWE workspace")
        jobs = JobsClient.from_client(client).with_retry(RetryPolicy(max_retries=0))

        def read(key, timeout):
            try:
                return jobs.with_options(timeout=timeout).get_job(workspace=WORKSPACE, name=key).data()
            except NotFoundError:
                return None

        def steps(job, timeout):
            response = (
                jobs.with_options(timeout=timeout)
                .list_attempt_steps(
                    workspace=WORKSPACE, job=job.id, attempt=job.attempt_id, query_params={"page_size": 3}
                )
                .page()
            )
            return response.items

        return cls(run_id, timing, read, steps, **kwargs)

    def remaining(self):
        remaining = self.until - self.clock()
        if remaining <= 0:
            raise TimeoutError("Observation deadline passed")
        return min(30, remaining)

    def pause(self):
        self.sleep(self.remaining())

    def _owned(self, job):
        attempt_id = getattr(job, "attempt_id", None)
        if (
            job.workspace != WORKSPACE
            or job.name != self.name
            or (job.custom_fields or {}).get("deepswe_run") != self.run_id
            or not job.id
            or self.job_id not in (None, job.id)
            or self.attempt_id not in (None, attempt_id)
        ):
            raise ValueError("Job or attempt identity changed")
        self.job_id = job.id
        if attempt_id:
            self.attempt_id = attempt_id
        return job

    def _read(self):
        while True:
            timeout = self.remaining()
            try:
                self.last_read = self.clock()
                job = self.read(self.job_id or self.name, timeout)
            except NemoHTTPError as error:
                if error.status_code < 500 and error.status_code not in (408, 429):
                    raise
            except TRANSIENT:
                pass
            else:
                self.remaining()
                return self._owned(job) if job is not None else None
            self.pause()

    def resolve(self, submit=None, *, submit_margin_s=30):
        """Never repeat a write, including on a 409 or a response lost after storage."""
        if submit is not None:
            if self.submitted or self.job_id is not None:
                raise ValueError("Already submitted")
            if self.clock() > self.times.start_not_after - submit_margin_s:
                raise NotSubmitted("not_submitted")
            self.submitted = True
            try:
                reply = submit(self.remaining())
            except NemoHTTPError as error:
                if error.status_code < 500 and error.status_code not in (408, 409, 429):
                    raise
            except TRANSIENT:
                pass
            else:
                self.remaining()
                self._owned(reply)
        while True:
            job = self._read()
            if job is None:
                if self.last_read > self.times.latest_start_at:
                    raise SubmissionUnknown("submission_unknown")
            elif job.status != "creation_pending" and job.attempt_id:
                return job
            self.pause()

    def wait(self, job, *, check_budget=None):
        self._owned(job)
        discrepancy = False
        missing = False
        while job.status not in TERMINAL:
            if self.clock() >= self.times.deadline_at:
                raise TimeoutError("Original observation deadline passed")
            if check_budget is not None:
                check_budget(self.remaining())
            fresh = self.clock() > self.times.latest_start_at
            if fresh and self.last_read <= self.times.latest_start_at:
                job = self._read()
                if not job:
                    raise SubmissionUnknown("Parent disappeared")
                if job.status in TERMINAL:
                    break
            steps = self.steps(job, self.remaining())
            self.remaining()
            seen = {s.name: s for s in steps}
            if (
                len(seen) != len(steps)
                or set(seen) - {"stage-environment", "agent-evaluate"}
                or any(s.attempt_id != self.attempt_id or s.job_id != self.job_id for s in steps)
            ):
                raise ValueError("Unexpected step history")
            absent = fresh and "agent-evaluate" not in seen
            if absent and missing:
                raise TransitionError("successor_missing")
            missing = absent
            both = len(seen) == 2 and all(s.status in TERMINAL for s in steps)
            if both and discrepancy:
                raise TransitionError("platform_transition_stuck")
            discrepancy = both
            self.pause()
            job = self._read()
            if not job:
                raise SubmissionUnknown("Parent disappeared")
        return job

    def cancel(self, jobs):
        if not self.job_id:
            raise SubmissionUnknown("Refusing unowned cancellation")
        while True:
            job = self._read()
            if job is None:
                raise SubmissionUnknown("Parent disappeared")
            if job.status in TERMINAL:
                return job
            if job.status not in ("creation_pending", "cancelling"):
                jobs.with_options(timeout=self.remaining(), retry=RetryPolicy(max_retries=0)).cancel_job(
                    workspace=WORKSPACE, name=job.id
                ).data()
            self.pause()


def reward(row, *, live):
    """Only binary, conclusive results backed by a collector record and launches."""
    from nemo_evals.jobs.gym_checkpoints import _for_scoring

    value = row.get("reward")
    merged = row.get("_nhx_collector_record")
    if not isinstance(merged, dict) or type(value) not in (int, float) or value not in (0, 1):
        return None
    if (
        type(merged.get("reward")) not in (float, int)
        or _for_scoring(row).get("reward") != value
        or merged.get("reward") != value
    ):
        return None
    launches = {"verifier": "confirmed"}
    if live:
        launches["agent"] = "confirmed"
    if row.get("_nhx_launches") != launches:
        return None
    for source in (row, merged):
        if (
            source.get("mask_sample", False) is not False
            or source.get("replayed_saved_patch")
            or source.get("inconclusive_attempts")
            or source.get("evaluation_completed", True) is not True
            or type(source.get("verification_attempts", 1)) is not int
            or source.get("verification_attempts", 1) != 1
            or source.get("agent_error")
            or source.get("agent_failed")
            or source.get("verifier_timeout_s") is not None
            or source.get("failure_kind")
            or "deepswe:test_deadline" in str(source.get("verifier_error", ""))
        ):
            return None
    if row.get("evaluation_completed") is not True or row.get("verification_attempts") != 1:
        return None
    response = row.get("response")
    if not isinstance(response, dict):
        return None
    if live:
        if response.get("status") != "completed":
            return None
    elif value != 1 or response.get("output") != [] or response.get("usage") is not None:
        return None
    return int(value)


def verdict(covered, expected, *, weekly=False, failed=False, min_partial_coverage=1.0):
    if not 0 < min_partial_coverage <= 1 or not 0 <= covered <= expected or expected <= 0:
        raise ValueError("Invalid coverage")
    if failed:
        return "failed"
    if covered == expected:
        return "complete"
    if weekly and covered >= math.ceil(expected * min_partial_coverage):
        return "partial"
    return "failed"
