# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""The node evidence collector against a fake node: kubelet logs, a rotating Tetragon export, and a pod listing."""

from __future__ import annotations

import hashlib
import hmac
import json
import os
from pathlib import Path

import sandbox_evidence_collector as collector


def _event(uid: str, binary: str, *, labeled: bool = True, namespace: str = "evals") -> str:
    pod = {"namespace": namespace, "uid": uid, "pod_labels": {"nemo-rl-job-id": "job-1"} if labeled else {}}
    return json.dumps({"process_exec": {"process": {"binary": binary, "pod": pod}}}) + "\n"


def test_collector_keeps_a_gone_pods_audit_and_kernel_events_across_export_rotation(tmp_path: Path, monkeypatch):
    export = tmp_path / "tetragon" / "tetragon.log"
    export.parent.mkdir()
    audit_dir = tmp_path / "pods" / "evals_host-0_uid-1" / "nemo-sandbox-audit"
    audit_dir.mkdir(parents=True)
    for name, value in {
        "NAMESPACE": "evals",
        "EXPORT": str(export),
        "POD_LOGS": str(tmp_path / "pods"),
        "SPOOL": str(tmp_path / "spool"),
        "POLL_S": 0.0,
    }.items():
        monkeypatch.setattr(collector, name, value)
    counters = iter(
        [
            dict.fromkeys(collector.LOSS_METRICS, 0.0),
            {**dict.fromkeys(collector.LOSS_METRICS, 0.0), "tetragon_missed_prog_probes_total": 2.0},
        ]
    )
    monkeypatch.setattr(collector, "loss_counters", lambda: next(counters))
    pod = {
        "metadata": {
            "name": "host-0",
            "namespace": "evals",
            "uid": "uid-1",
            "labels": {"nemo-rl-job-id": "job-1"},
            "creationTimestamp": "2026-12-18T10:00:00Z",
        },
        "spec": {"nodeName": "node-a", "containers": [{"name": "host"}, {"name": "nemo-sandbox-audit"}]},
        "status": {"phase": "Pending"},
    }
    listing = [[pod]]
    monkeypatch.setattr(collector, "list_pods", lambda: listing[0])

    late = _event("uid-1", "/bin/late")
    export.write_text(
        _event("uid-1", "/bin/sh")
        + _event("uid-1", "/bin/x", labeled=False)
        + _event("other", "/a")
        + _event("uid-2", "/b", namespace="elsewhere")
        + late[:20]  # Tetragon is mid-write
    )
    (audit_dir / "0.log").write_text('2026-12-18T10:00:01Z stdout F {"seq":0}\n2026-12-18T10:00:01Z stdout P {"se')
    c = collector.Collector()
    c.poll()

    # Tetragon rotates: the unread tail of the old file is still read, then the new file.
    with export.open("a") as handle:
        handle.write(late[20:] + _event("uid-1", "/usr/bin/curl"))
    export.rename(export.with_name("tetragon-2026-12-18T10-00-02.log"))
    export.write_text(_event("uid-1", "/usr/bin/python3"))
    with (audit_dir / "0.log").open("a") as handle:
        handle.write('q":1}\n')
    listing[0] = []
    c.poll()  # gone from the API: marked gone, its last log lines still read
    c.poll()

    evidence = c.evidence("job-1", since=0)
    (entry,) = evidence["pods"]
    assert [e["process_exec"]["process"]["binary"] for e in entry["tetragon_events"]] == [
        "/bin/sh",
        "/bin/late",
        "/usr/bin/curl",
        "/usr/bin/python3",
    ]
    assert entry["tetragon_events"][0]["process_exec"]["process"]["pod"] == {"container": {"name": None}}
    assert entry["audit"]["nemo-sandbox-audit"] == [
        '2026-12-18T10:00:01Z stdout F {"seq":0}',
        '2026-12-18T10:00:01Z stdout P {"seq":1}',
    ]
    assert entry["complete"] and entry["gone_at"]
    assert entry["loss"]["status"] == "possible"
    assert evidence["node_gaps"] == []
    assert c.evidence("job-1", since=4_000_000_000)["pods"] == []
    # Created in the same second the caller started: creationTimestamp is truncated to the second.
    assert len(c.evidence("job-1", since=collector.created_epoch(entry["pod"]) + 0.9)["pods"]) == 1
    assert c.evidence("job-2", since=0)["pods"] == []

    # The signature is HMAC-SHA256 over the canonical JSON, so a verifier recomputes it from the body alone.
    key = os.urandom(32)
    body = json.loads(json.dumps(evidence))
    expected = hmac.new(key, json.dumps(body, sort_keys=True, separators=(",", ":")).encode(), hashlib.sha256)
    assert collector.sign(key, evidence) == expected.hexdigest()
    assert collector.loss_delta({"a": 1}, None)["status"] == "unknown"
    # Restarted mid-pod with its counters back above where they started: still unknown.
    started = {**dict.fromkeys(collector.LOSS_METRICS, 0.0), collector.TETRAGON_START: 100.0}
    restarted = {**started, collector.TETRAGON_START: 200.0, "tetragon_missed_prog_probes_total": 1.0}
    assert collector.loss_delta(started, restarted)["reason"] == "tetragon_restarted"
