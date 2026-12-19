# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0


"""Build public evidence from trusted IDs, typed counters and fixed causes only."""

import json
import os
import re
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Any
from xml.etree import ElementTree as ET

CAUSES = {
    "inconclusive",
    "no_checkpoint",
    "not_submitted",
    "successor_missing",
    "platform_transition_stuck",
    "submission_unknown",
    "helix_request_failed",
    "storage_failed",
    "invalid_evidence",
    "deadline_exceeded",
    "interrupted",
    "driver_failed",
    "shared_budget_exhausted",
    "unresolved_usage",
    "invalid_model_evidence",
    "missing_preflight",
    "episode_count_mismatch",
    "publication_failed",
}


def alert(slot, now, *, claimed, terminal, published, notified, recovery_s, poll_s=60):
    """Decision for an independent observer. Poll one interval before the recovery reserve."""
    if not claimed and now >= slot + 3600:
        return "missed_start"
    if not published and terminal:
        return "driver_failed"
    if not published and now + poll_s >= slot + 72 * 3600 - recovery_s:
        return "recovery_required"
    if published and terminal and not notified:
        return "notification_failed"
    return None


def _save_once(path, data):
    # Stage on the same filesystem. Competing recoveries may publish only identical bytes.
    with NamedTemporaryFile(dir=path.parent) as stream:
        stream.write(data)
        stream.flush()
        os.fsync(stream.fileno())
        try:
            os.link(stream.name, path)
        except FileExistsError:
            if path.read_bytes() != data:
                raise ValueError("Conflicting final report") from None


def publish(directory: Path, ids, raw):
    """Write the final JSON last. A completed zero is a valid evaluation."""
    if not ids or len(ids) != len(set(ids)) or raw["verdict"] not in ("complete", "partial", "failed"):
        raise ValueError("Invalid deployment report")
    out: dict[str, Any] = {"verdict": raw["verdict"], "tasks": [], "late": raw.get("late") is True}
    for key in ("workspace", "deployment", "run_id", "job_id", "attempt_id", "profile"):
        if key in raw:
            if not re.fullmatch(r"[A-Za-z0-9_-]{1,120}", raw[key]):
                raise ValueError("Invalid report identity")
            out[key] = raw[key]
    for key in ("approval_sha256", "environment_sha256", "runtime_sha256", "gym", "data"):
        if key in raw and re.fullmatch("[0-9a-f]{40}|[0-9a-f]{64}", raw[key]):
            out[key] = raw[key]
    for key in (
        "preflight_tokens",
        "startup_tokens",
        "known_tokens",
        "deliveries",
        "unresolved",
        "transport_failures",
        "attributed_rollouts",
        "builder",
        "concurrency",
        "checkpoint_count",
        "slot_at",
        "deadline_at",
        "release_not_before",
    ):
        if type(raw.get(key)) is int and raw[key] >= 0:
            out[key] = raw[key]
    if raw.get("cause") in CAUSES:
        out["cause"] = raw["cause"]
    if raw.get("cleanup") in ("worker", "ttl"):
        out["cleanup"] = raw["cleanup"]
    if raw.get("submission") in ("observed", "unknown", "not_submitted"):
        out["submission"] = raw["submission"]
    for flag in ("host_closed", "episodes_closed"):
        if type(raw.get(flag)) is bool:
            out[flag] = raw[flag]
    roles = ("agent", "verifier")
    counts = raw.get("episode_counts")
    if isinstance(counts, dict) and all(type(counts.get(role)) is int and counts[role] >= 0 for role in roles):
        out["episode_counts"] = {role: counts[role] for role in roles}
    out["launches"] = {role: {"confirmed": 0, "unknown": 0} for role in roles}
    if "budget" in raw:
        budget = raw["budget"]
        state = budget.get("state")
        out["budget"] = {"state": state if state in ("ok", "low", "exhausted") else "unknown"}
        if type(budget.get("observed_at")) in (int, float):
            out["budget"]["observed_at"] = budget["observed_at"]
        cost = raw.get("cost_usd")
        out.update(
            model="azure/openai/gpt-6-luna",
            effort="xhigh",
            codex="0.144.4",
            cost_usd=cost if type(cost) in (float, int) else None,
        )
    rows = {row["task_id"]: row for row in raw.get("tasks", [])}
    if len(rows) != len(raw.get("tasks", [])) or set(rows) - set(ids):
        raise ValueError("Foreign or duplicate report tasks")
    suite = ET.Element("testsuite", name="DeepSWE", tests=str(len(ids)))
    solved = completed = failed = 0
    for task in ids:
        row = rows.get(task, {})
        reward = row.get("reward")
        if reward is not None and (type(reward) not in (int, float) or reward not in (0, 1)):
            raise ValueError("Invalid report reward")
        cause = row.get("cause", out.get("cause"))
        case = ET.SubElement(suite, "testcase", name=task)
        if reward is None:
            cause = cause if cause in CAUSES else "inconclusive"
            # A failed checkpoint is also missing from the conclusive denominator.
            if task in rows and cause != "no_checkpoint":
                failed += 1
            ET.SubElement(case, "skipped" if out["verdict"] == "partial" else "failure", message=cause)
        else:
            cause = None
            completed += 1
            solved += int(reward)
        launches = {}
        for role in roles:
            state = row.get("launches", {}).get(role)
            if state in ("confirmed", "unknown"):
                launches[role] = state
                out["launches"][role][state] += 1
        delivery = row.get("delivery")
        out["tasks"].append(
            dict(
                task_id=task,
                launches=launches,
                reward=reward,
                cause=cause,
                delivery=delivery if delivery in ("delivered", "not_sent", "possibly_delivered") else None,
            )
        )
    if (
        raw.get("solved", solved) != solved
        or raw.get("conclusive", completed) != completed
        or (out["verdict"] == "complete" and completed != len(ids))
    ):
        raise ValueError("Inconsistent final report")
    if out["verdict"] == "failed" and len(ids) == completed:
        suite.set("tests", str(len(ids) + 1))
        ET.SubElement(
            ET.SubElement(suite, "testcase", name="run"), "failure", message=out.get("cause", "driver_failed")
        )
    suite.set("failures", str(len(suite.findall("testcase/failure"))))
    suite.set("skipped", str(len(suite.findall("testcase/skipped"))))
    out.update(
        expected=len(ids),
        missing=len(ids) - completed,
        failed=failed,
        conclusive=completed,
        solved=solved,
        unsolved=completed - solved,
        solved_over_conclusive=solved / completed if completed else None,
        solved_over_expected=solved / len(ids),
    )
    content = json.dumps(out, sort_keys=True, allow_nan=False).encode()
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    _save_once(directory / "deepswe-junit.xml", ET.tostring(suite, encoding="utf-8", xml_declaration=True))
    _save_once(directory / "deepswe-evidence.json", content)
    return out
