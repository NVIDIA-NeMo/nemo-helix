# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Bounded-concurrency job submission, reconciliation, cancellation, and deletion."""

from __future__ import annotations

import logging
from collections.abc import Callable, Sequence
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Literal

from redact import redact

log = logging.getLogger("stress")

SubmitStatus = Literal["accepted", "refused", "ambiguous"]


@dataclass(frozen=True)
class SubmitOutcome:
    name: str
    workspace: str
    status: SubmitStatus
    submit_started_at: float
    submitted_at: float
    created_wall: str
    error: str | None = None


@dataclass(frozen=True)
class PoolSubmitResult:
    all_accepted: bool
    outcomes: dict[str, SubmitOutcome]
    accepted: list[tuple[str, str]]
    refused: list[tuple[str, str]]
    ambiguous: list[tuple[str, str]]


@dataclass(frozen=True)
class PoolDeleteResult:
    deleted_at: dict[str, float]
    errors: dict[str, str]


def submit_jobs_pool(
    assignments: Sequence[tuple[str, str]],
    submit_fn: Callable[[str, str], bool],
    *,
    concurrency: int,
    clock: Callable[[], float],
    on_before_submit: Callable[[str, str, float, str], None] | None = None,
    on_outcome: Callable[[SubmitOutcome], None] | None = None,
    reconcile_fn: Callable[[Sequence[tuple[str, str]]], set[str]] | None = None,
    on_poll: Callable[[], bool] | None = None,
    poll_interval_s: float | None = None,
) -> PoolSubmitResult:
    """Submit jobs up to ``concurrency`` in flight, stopping new submits on the first failure.

    ``on_poll`` runs about every ``poll_interval_s``; returning ``True`` stops new submits.
    """
    limit = max(concurrency, 1)
    outcomes: dict[str, SubmitOutcome] = {}
    accepted: list[tuple[str, str]] = []
    refused: list[tuple[str, str]] = []
    ambiguous: list[tuple[str, str]] = []
    aborted = False

    def _record_outcome(outcome: SubmitOutcome) -> None:
        outcomes[outcome.name] = outcome
        if on_outcome is not None:
            on_outcome(outcome)
        if outcome.status == "accepted":
            accepted.append((outcome.name, outcome.workspace))
        elif outcome.status == "refused":
            refused.append((outcome.name, outcome.workspace))
        else:
            ambiguous.append((outcome.name, outcome.workspace))

    def _run_one(name: str, space: str, started_at: float, created_wall: str) -> SubmitOutcome:
        try:
            ok = submit_fn(name, space)
        except Exception as exc:
            finished_at = clock()
            return SubmitOutcome(
                name=name,
                workspace=space,
                status="ambiguous",
                submit_started_at=started_at,
                submitted_at=finished_at,
                created_wall=created_wall,
                error=redact(f"{type(exc).__name__}: {exc}"),
            )
        finished_at = clock()
        if ok:
            return SubmitOutcome(
                name=name,
                workspace=space,
                status="accepted",
                submit_started_at=started_at,
                submitted_at=finished_at,
                created_wall=created_wall,
            )
        return SubmitOutcome(
            name=name,
            workspace=space,
            status="refused",
            submit_started_at=started_at,
            submitted_at=finished_at,
            created_wall=created_wall,
            error="submit refused",
        )

    last_poll = clock()
    poll_cadence = (
        poll_interval_s if (on_poll is not None and poll_interval_s is not None and poll_interval_s > 0) else None
    )

    def _maybe_poll() -> bool:
        nonlocal last_poll
        if on_poll is None or poll_cadence is None:
            return False
        now = clock()
        if now - last_poll < poll_cadence:
            return False
        try:
            stop = on_poll()
        except Exception as exc:
            log.error("error polling status during submit burst: %s", redact(str(exc)))
            last_poll = clock()
            return True
        last_poll = clock()
        return stop

    if limit == 1:
        for name, space in assignments:
            started_at = clock()
            created_wall = _utc_now_iso()
            if on_before_submit is not None:
                on_before_submit(name, space, started_at, created_wall)
            outcome = _run_one(name, space, started_at, created_wall)
            _record_outcome(outcome)
            if outcome.status != "accepted":
                aborted = True
                break
            if _maybe_poll():
                aborted = True
                break
    else:
        pending_iter = iter(assignments)
        in_flight: dict[Future[SubmitOutcome], tuple[str, str]] = {}
        with ThreadPoolExecutor(max_workers=limit) as executor:
            while len(in_flight) < limit:
                item = next(pending_iter, None)
                if item is None:
                    break
                name, space = item
                started_at = clock()
                created_wall = _utc_now_iso()
                if on_before_submit is not None:
                    on_before_submit(name, space, started_at, created_wall)
                future = executor.submit(_run_one, name, space, started_at, created_wall)
                in_flight[future] = item
            while in_flight:
                timeout = max(0.0, last_poll + poll_cadence - clock()) if poll_cadence is not None else None
                done, _ = wait(tuple(in_flight), timeout=timeout, return_when=FIRST_COMPLETED)
                for future in done:
                    in_flight.pop(future)
                    outcome = future.result()
                    _record_outcome(outcome)
                    if outcome.status != "accepted":
                        aborted = True
                if _maybe_poll():
                    aborted = True
                while not aborted and len(in_flight) < limit:
                    item = next(pending_iter, None)
                    if item is None:
                        break
                    name, space = item
                    started_at = clock()
                    created_wall = _utc_now_iso()
                    if on_before_submit is not None:
                        on_before_submit(name, space, started_at, created_wall)
                    future = executor.submit(_run_one, name, space, started_at, created_wall)
                    in_flight[future] = item

    if aborted and ambiguous and reconcile_fn is not None:
        try:
            landed = reconcile_fn(list(ambiguous))
        except Exception as exc:
            log.error("error reconciling %d ambiguous submit(s): %s", len(ambiguous), redact(str(exc)))
            landed = set()
        if landed:
            still_ambiguous: list[tuple[str, str]] = []
            for name, space in ambiguous:
                if name in landed:
                    previous = outcomes[name]
                    promoted = SubmitOutcome(
                        name=name,
                        workspace=space,
                        status="accepted",
                        submit_started_at=previous.submit_started_at,
                        submitted_at=previous.submitted_at,
                        created_wall=previous.created_wall,
                        error=None,
                    )
                    outcomes[name] = promoted
                    accepted.append((name, space))
                    if on_outcome is not None:
                        on_outcome(promoted)
                else:
                    still_ambiguous.append((name, space))
            ambiguous = still_ambiguous

    all_accepted = not aborted and len(accepted) == len(assignments)
    return PoolSubmitResult(
        all_accepted=all_accepted,
        outcomes=outcomes,
        accepted=accepted,
        refused=refused,
        ambiguous=ambiguous,
    )


def cancel_jobs_pool(
    targets: Sequence[tuple[str, str]],
    cancel_fn: Callable[[str, str], None],
    *,
    concurrency: int,
) -> dict[str, str]:
    """Cancel jobs up to ``concurrency`` at once; returns ``{name: error}`` for unexpected failures."""
    if not targets:
        return {}
    limit = max(concurrency, 1)
    errors: dict[str, str] = {}
    if limit == 1:
        for name, space in targets:
            try:
                cancel_fn(name, space)
            except Exception as exc:
                errors[name] = redact(f"{type(exc).__name__}: {exc}")
        return errors

    with ThreadPoolExecutor(max_workers=limit) as executor:
        futures = {executor.submit(cancel_fn, name, space): name for name, space in targets}
        for future, name in futures.items():
            try:
                future.result()
            except Exception as exc:
                errors[name] = redact(f"{type(exc).__name__}: {exc}")
    return errors


def delete_jobs_pool(
    targets: Sequence[tuple[str, str]],
    delete_fn: Callable[[str, str], None],
    *,
    concurrency: int,
    clock: Callable[[], float],
) -> PoolDeleteResult:
    """Delete jobs up to ``concurrency`` at once, collecting timestamps on the coordinator thread."""
    if not targets:
        return PoolDeleteResult(deleted_at={}, errors={})
    limit = max(concurrency, 1)
    deleted_at: dict[str, float] = {}
    errors: dict[str, str] = {}

    def _run_delete(name: str, space: str) -> float:
        delete_fn(name, space)
        return clock()

    if limit == 1:
        for name, space in targets:
            try:
                deleted_at[name] = _run_delete(name, space)
            except Exception as exc:
                errors[name] = redact(f"{type(exc).__name__}: {exc}")
        return PoolDeleteResult(deleted_at=deleted_at, errors=errors)

    with ThreadPoolExecutor(max_workers=limit) as executor:
        futures = {executor.submit(_run_delete, name, space): name for name, space in targets}
        for future, name in futures.items():
            try:
                deleted_at[name] = future.result()
            except Exception as exc:
                errors[name] = redact(f"{type(exc).__name__}: {exc}")
    return PoolDeleteResult(deleted_at=deleted_at, errors=errors)


def _utc_now_iso() -> str:
    return datetime.now(UTC).isoformat()
