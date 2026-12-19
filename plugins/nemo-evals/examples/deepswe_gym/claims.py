# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Non-renewable run claims. Keep the run marker for manual recovery."""

from dataclasses import asdict, fields
from datetime import UTC, datetime
from hashlib import sha256

from kubernetes.client.exceptions import ApiException

from .driver import WORKSPACE, Timing, validate_run_id

LIVE = "deepswe-live"


def scheduled_run_id(deployment, schedule, timestamp):
    slot = datetime.fromisoformat(timestamp)
    if slot.tzinfo is None:
        raise ValueError("Expected scheduled timestamp with UTC offset")
    identity = "\n".join((deployment, schedule, slot.astimezone(UTC).isoformat()))
    return "weekly-" + sha256(identity.encode()).hexdigest()[:32]


def weekly_slot(job, namespace, cron_uid):
    """Use the owner and nominal UTC slot. Different Jobs for the same slot collide."""
    (owner,) = job.metadata.owner_references or []
    stamp = job.metadata.annotations["batch.kubernetes.io/cronjob-scheduled-timestamp"]
    slot = datetime.fromisoformat(stamp)
    if slot.tzinfo is None:
        raise ValueError("Expected an offset-aware scheduled timestamp")
    utc = slot.astimezone(UTC)
    if (
        owner.kind != "CronJob"
        or owner.controller is not True
        or owner.name != "weekly-deepswe-gym"
        or not cron_uid
        or owner.uid != cron_uid
        or utc.weekday() != 6
        or (utc.hour, utc.minute, utc.second, utc.microsecond) != (7, 17, 0, 0)
    ):
        raise ValueError("Unexpected weekly slot or owner")
    return scheduled_run_id(namespace, "17 7 * * 0", stamp), int(utc.timestamp())


def validate_owner(job, name, uid, *, recovery):
    if not uid or not name or job.metadata.name != name or job.metadata.uid != uid:
        raise ValueError("Owning Job identity changed")
    terminal = any(c.type in ("Complete", "Failed") and c.status == "True" for c in job.status.conditions or [])
    if recovery != terminal:
        raise ValueError("Driver Job must be terminal only during recovery")


class ClaimConflict(RuntimeError):
    """A confirmed 409, distinct from an ambiguous write."""


class Claims:
    def __init__(self, api, namespace, clock):
        self.api = api
        self.namespace = namespace
        self.clock = clock

    def _read(self, name):
        return self.api.read_namespaced_config_map(name, self.namespace)

    def _create(self, name, data):
        metadata = {"name": name}
        if name != LIVE:
            metadata["labels"] = {"app": "deepswe-gym", "claim-type": "run"}
        try:
            created = self.api.create_namespaced_config_map(
                self.namespace, {"apiVersion": "v1", "kind": "ConfigMap", "metadata": metadata, "data": data}
            )
        except ApiException as error:
            if error.status == 409:
                raise ClaimConflict("Claim already exists") from error
            raise
        if not created.metadata.uid or created.data != data:
            raise RuntimeError("Unconfirmed creation")
        return created

    def _release_previous(self):
        try:
            previous = self._read(LIVE)
        except ApiException as error:
            if error.status != 404:
                raise
            return
        if (
            not previous.metadata.uid
            or previous.data["state"] != "finished"
            or self.clock() < int(previous.data["release_not_before"])
        ):
            raise RuntimeError(f"Live work held by {previous.data['run_id']}")
        self.api.delete_namespaced_config_map(
            LIVE, self.namespace, body={"preconditions": {"uid": previous.metadata.uid}}
        )

    def acquire(self, *, run_id, owner, owner_uid, expiry, timing, live, report, approval="", weekly=False):
        validate_run_id(run_id)

        def check():
            now = self.clock()
            if not timing.claim_time <= now < min(expiry, timing.start_not_after) or now > timing.slot_at + 3600:
                raise ValueError("Invalid claim time or expired request")

        check()
        if not all((owner, owner_uid, report)):
            raise ValueError("Missing driver or report location")
        data = {k: str(v) for k, v in asdict(timing).items()} | {
            "run_id": run_id,
            "owner": owner,
            "owner_uid": owner_uid,
            "expires_at": str(expiry),
            "deployment": self.namespace,
            "workspace": WORKSPACE,
            "job": f"deepswe-{run_id}",
            "report": report,
            "state": "held",
            "approval": approval,
            "weekly": str(weekly).lower(),
            "mode": "live" if live else "golden",
        }
        lease = None
        if live:
            self._release_previous()
            check()
            lease = self._create(LIVE, data.copy())
        try:
            check()
        except ValueError:
            if lease is not None:
                self.finish(lease)
            raise
        try:
            marker = self._create(f"deepswe-run-{run_id}", data)
        except ClaimConflict:
            if lease is not None:
                self.finish(lease)
            raise
        return lease or marker

    def recover(self, run_id, batch):
        validate_run_id(run_id)
        marker = self._read(LIVE)
        data = marker.data
        if (
            data["run_id"] != run_id
            or data["deployment"] != self.namespace
            or data["workspace"] != WORKSPACE
            or data["job"] != f"deepswe-{run_id}"
            or data["mode"] != "live"
            or data["state"] != "held"
        ):
            raise ValueError("Unexpected claim")
        owner = batch.read_namespaced_job(data["owner"], self.namespace)
        validate_owner(owner, data["owner"], data["owner_uid"], recovery=True)
        return marker, Timing(**{f.name: int(data[f.name]) for f in fields(Timing)})

    def finish(self, lease, *, release=False):
        """Drop only the verified lease. Keep the run marker and the old time fence on uncertain paths."""
        if release and lease.data["mode"] == "live":
            if (
                lease.metadata.name != LIVE
                or not lease.metadata.uid
                or not lease.metadata.resource_version
                or lease.data["state"] != "held"
                or lease.data["deployment"] != self.namespace
            ):
                raise ValueError("Unexpected live claim")
            self.api.delete_namespaced_config_map(
                LIVE,
                self.namespace,
                body={"preconditions": {"uid": lease.metadata.uid, "resourceVersion": lease.metadata.resource_version}},
            )
            return
        if lease.data["mode"] == "live":
            self.api.patch_namespaced_config_map(
                LIVE,
                self.namespace,
                [
                    {"op": "test", "path": "/metadata/uid", "value": lease.metadata.uid},
                    {"op": "test", "path": "/data/run_id", "value": lease.data["run_id"]},
                    {"op": "replace", "path": "/data/state", "value": "finished"},
                ],
            )
