# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0


"""Offline reporting, slot identity and recovery controls."""

import json
import sys
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace as Obj
from xml.etree import ElementTree as ET

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "plugins/nemo-evals/examples"))
from deepswe_gym import reporting  # noqa:E402
from deepswe_gym.claims import weekly_slot  # noqa:E402


@pytest.mark.parametrize(
    "size,covered,verdict",
    [(3, 3, "complete"), (113, 90, "failed"), (113, 91, "partial"), (113, 112, "partial"), (113, 113, "complete")],
)
def test_public_artifacts_are_sanitized_and_final(tmp_path, size, covered, verdict):
    ids = [f"task-{i}" for i in range(size)]
    rows = [
        dict(task_id=t, reward=0 if i < covered else None, cause="sentinel", command="sentinel")
        for i, t in enumerate(ids)
    ]
    raw = dict(
        run_id="run",
        workspace="deepswe-e2e",
        deployment="fixture",
        verdict=verdict,
        tasks=rows,
        expected=size,
        solved=0,
        conclusive=covered,
        missing=size - covered,
        headers="sentinel",
        cause="sentinel",
    )
    reporting.publish(tmp_path, ids, raw)
    assert {p.name for p in tmp_path.iterdir()} == {"deepswe-evidence.json", "deepswe-junit.xml"}
    assert all("sentinel" not in p.read_text() for p in tmp_path.iterdir())
    data = json.loads((tmp_path / "deepswe-evidence.json").read_bytes())
    assert data["verdict"] == verdict and len(data["tasks"]) == size
    assert len(ET.parse(tmp_path / "deepswe-junit.xml").findall("testcase")) == size
    assert reporting.publish(tmp_path, ids, raw) == data
    with pytest.raises(ValueError):
        reporting.publish(tmp_path, ids, raw | {"solved": 1})


def test_missed_slot_and_failure_before_setup(tmp_path):
    ids = ["first", "second", "third"]
    raw = dict(run_id="run", workspace="deepswe-e2e", deployment="fixture", verdict="failed", cause="storage_failed")
    data = reporting.publish(tmp_path, ids, raw)
    assert data["missing"] == 3 and len(data["tasks"]) == 3
    assert (
        reporting.alert(100, 3701, claimed=False, terminal=False, published=False, notified=False, recovery_s=3600)
        == "missed_start"
    )
    assert (
        reporting.alert(100, 120, claimed=True, terminal=True, published=False, notified=False, recovery_s=3600)
        == "driver_failed"
    )
    assert (
        reporting.alert(100, 120, claimed=True, terminal=True, published=True, notified=False, recovery_s=3600)
        == "notification_failed"
    )
    assert (
        reporting.alert(
            100,
            100 + 72 * 3600 - 3600 - 60,
            claimed=True,
            terminal=False,
            published=False,
            notified=False,
            recovery_s=3600,
        )
        == "recovery_required"
    )


def test_weekly_id_belongs_to_schedule_not_job_attempt():
    meta = Obj(
        owner_references=[Obj(kind="CronJob", name="weekly-deepswe-gym", controller=True, uid="approved")],
        annotations={"batch.kubernetes.io/cronjob-scheduled-timestamp": "2026-12-20T07:17:00Z"},
    )
    job = Obj(metadata=meta)
    one = weekly_slot(job, "example-dev", "approved")
    assert one[0].startswith("weekly-") and one[1] == int(datetime(2026, 12, 20, 7, 17, tzinfo=UTC).timestamp())
    meta.annotations["batch.kubernetes.io/cronjob-scheduled-timestamp"] = "2026-12-20T08:17:00+01:00"
    assert weekly_slot(job, "example-dev", "approved") == one
    with pytest.raises(ValueError):
        weekly_slot(job, "example-dev", "changed")
    meta.annotations["batch.kubernetes.io/cronjob-scheduled-timestamp"] = "2026-12-21T07:17:00Z"
    with pytest.raises(ValueError):
        weekly_slot(job, "example-dev", "approved")


@pytest.mark.parametrize("delivery", ["delivered", "possibly_delivered", "not_sent"])
def test_preserve_gym_delivery(delivery, tmp_path):
    from deepswe_gym.reconcile import summary

    raw = summary(["one"], {0: {"_ng_failure_record": {"delivery": delivery}}}, {}, live=True)
    assert reporting.publish(tmp_path, ["one"], raw)["tasks"][0]["delivery"] == delivery


def test_public_evidence_separates_unknown_launches_from_missing_checkpoints(tmp_path):
    from deepswe_gym.reconcile import summary

    ids = ["one", "two", "three"]
    rows = {
        0: {
            "_nhx_launches": {"agent": "confirmed", "verifier": "unknown"},
            "_nhx_episode_ids": {"agent": "secret-a", "verifier": "secret-b"},
        },
        1: {"_nhx_launches": {"agent": "confirmed"}, "_nhx_episode_ids": {"agent": "secret-c"}},
    }
    result = summary(ids, rows, {}, live=True)
    result.update(
        submission="observed",
        host_closed=True,
        episodes_closed=False,
        episode_counts={"agent": 2, "verifier": 1, "secret": 999},
    )
    data = reporting.publish(tmp_path, ids, result)
    assert data["launches"] == {
        "agent": {"confirmed": 2, "unknown": 0},
        "verifier": {"confirmed": 0, "unknown": 1},
    }
    assert data["tasks"][0]["launches"] == {"agent": "confirmed", "verifier": "unknown"}
    assert data["tasks"][2]["launches"] == {}
    assert data["tasks"][2]["cause"] == "no_checkpoint"
    assert data["failed"] == 2 and data["missing"] == 3 and data["checkpoint_count"] == 2
    assert data["episode_counts"] == {"agent": 2, "verifier": 1}
    assert data["host_closed"] is True and data["episodes_closed"] is False
    assert data["submission"] == "observed"
    assert "secret" not in json.dumps(data)


def test_malformed_launch_is_not_downgraded_to_missing():
    from deepswe_gym.reconcile import summary

    with pytest.raises(ValueError):
        summary(["one"], {0: {"_nhx_launches": {"verifier": "raw-command"}}}, {}, live=False)


def test_public_failure_uses_a_known_cause_per_task(tmp_path):
    result = reporting.publish(
        tmp_path, ["task"], dict(verdict="failed", cause="not_submitted", submission="not_submitted")
    )
    assert result["tasks"][0]["cause"] == "not_submitted"
    assert result["submission"] == "not_submitted" and result["failed"] == 0
