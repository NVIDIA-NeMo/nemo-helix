# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""The sandbox evidence collector: one per node, it keeps what a sandbox pod left on the node after the pod is gone.

Runs as a DaemonSet with ``python3`` on this file mounted from the extension ConfigMap, standard library only. Every ``POLL_S`` it

* lists the namespace's pods on its node that carry ``LABEL`` (the job a sandbox belongs to),
* copies new lines from each such pod's audit sidecar log under ``/var/log/pods``, which the kubelet deletes with the
  pod,
* reads new lines from the Tetragon JSON export, following it across rotation, and keeps the events of those pods,
  each without ``node_labels`` and with its process's and parent's ``pod`` cut to the container name (the node and
  the pod are described once, beside them),
* samples Tetragon's event-loss counters when a pod is first seen and once it is gone, so a reader can tell whether
  the node lost kernel events while the pod ran.

``GET /v1/jobs/{job}/evidence?since=EPOCH`` (bearer ``TOKEN_FILE``) returns the job's pods created at or after
``since``, as ``{"evidence": {...}, "signature": hex}``: HMAC-SHA256 under ``KEY_FILE`` over the canonical JSON of
``evidence`` (sorted keys, no spaces). Anything the collector could not see is listed under ``gaps``.

Spooled data lives in ``SPOOL``; mount it from the node so it survives the collector pod being replaced.
"""

import calendar
import glob
import hashlib
import hmac
import json
import os
import re
import shutil
import ssl
import threading
import time
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

SCHEMA = "nemo.sandbox-evidence/v1"
ENV = os.environ
NODE = ENV.get("NODE_NAME", "")
NAMESPACE = ENV.get("NAMESPACE", "")
LABEL = ENV.get("LABEL", "nemo-rl-job-id")
AUDIT_CONTAINERS = [name for name in ENV.get("AUDIT_CONTAINERS", "nemo-sandbox-audit").split(",") if name]
EXPORT = ENV.get("TETRAGON_EXPORT", "/var/log/tetragon/tetragon.log")
METRICS = ENV.get("TETRAGON_METRICS", "")
POD_LOGS = ENV.get("POD_LOGS", "/var/log/pods")
SPOOL = ENV.get("SPOOL", "/spool")
KEY_FILE = ENV.get("KEY_FILE", "/var/run/nemo-sandbox-evidence/key")
TOKEN_FILE = ENV.get("TOKEN_FILE", "/var/run/nemo-sandbox-evidence/token")
PORT = int(ENV.get("PORT", "8090"))
POLL_S = float(ENV.get("POLL_S", "2"))
RETAIN_S = float(ENV.get("RETAIN_S", "86400"))
#: A pod's creationTimestamp has whole seconds, and ``since`` comes from the caller's clock, not the API server's.
SINCE_SLACK_S = 5.0
API = ENV.get("KUBERNETES_API", "https://kubernetes.default.svc")
SA_DIR = "/var/run/secrets/kubernetes.io/serviceaccount"
#: Tetragon counters that move when the node drops kernel events before they reach the export.
LOSS_METRICS = (
    "tetragon_observer_ringbuf_events_lost_total",
    "tetragon_observer_ringbuf_queue_events_lost_total",
    "tetragon_missed_prog_probes_total",
    "tetragon_missed_link_probes_total",
    "tetragon_export_ratelimit_events_dropped_total",
)
#: Changes when Tetragon restarts; it sees no events while down, and its counters start over.
TETRAGON_START = "process_start_time_seconds"
LOSS_LINE = re.compile(r"^(" + "|".join((*LOSS_METRICS, TETRAGON_START)) + r")(\{[^}]*\})?\s+([0-9.eE+-]+)$")
STARTED_AT = time.time()
LOCK = threading.Lock()


def read_secret(path):
    try:
        with open(path, "rb") as handle:
            return handle.read().strip() or None
    except OSError:
        return None


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"))


def sign(key, evidence):
    return hmac.new(key, canonical(evidence).encode(), hashlib.sha256).hexdigest() if key else None


def write_json(path, value):
    tmp = path + ".tmp"
    with open(tmp, "w") as handle:
        json.dump(value, handle, sort_keys=True)
    os.replace(tmp, path)


def read_json(path, default):
    try:
        with open(path) as handle:
            return json.load(handle)
    except (OSError, ValueError):
        return default


def loss_counters():
    """Sum of each loss counter across its labels, or None when Tetragon's metrics can't be read."""
    if not METRICS:
        return None
    try:
        with urllib.request.urlopen(METRICS, timeout=5) as response:
            text = response.read().decode(errors="replace")
    except Exception:
        return None
    totals = dict.fromkeys((*LOSS_METRICS, TETRAGON_START), 0.0)
    for line in text.splitlines():
        match = LOSS_LINE.match(line)
        if match:
            totals[match.group(1)] += float(match.group(3))
    return totals


def list_pods():
    """This node's pods in NAMESPACE that carry LABEL, or None when the API can't be read."""
    token = read_secret(f"{SA_DIR}/token")
    query = urllib.parse.urlencode({"labelSelector": LABEL, "fieldSelector": f"spec.nodeName={NODE}"})
    request = urllib.request.Request(
        f"{API}/api/v1/namespaces/{NAMESPACE}/pods?{query}",
        headers={"Authorization": f"Bearer {token.decode() if token else ''}"},
    )
    context = ssl.create_default_context(cafile=f"{SA_DIR}/ca.crt") if os.path.exists(f"{SA_DIR}/ca.crt") else None
    try:
        with urllib.request.urlopen(request, timeout=10, context=context) as response:
            return json.load(response).get("items", [])
    except Exception:
        return None


def pod_view(pod):
    metadata, spec, status = pod.get("metadata", {}), pod.get("spec", {}), pod.get("status", {})
    return {
        "name": metadata.get("name"),
        "namespace": metadata.get("namespace"),
        "uid": metadata.get("uid"),
        "labels": metadata.get("labels") or {},
        "created_at": metadata.get("creationTimestamp"),
        "node": spec.get("nodeName"),
        "phase": status.get("phase"),
        "containers": [c.get("name") for c in [*spec.get("initContainers", []), *spec.get("containers", [])]],
    }


def created_epoch(view):
    value = view.get("created_at")
    if not value:
        return 0.0
    return float(calendar.timegm(time.strptime(value, "%Y-%m-%dT%H:%M:%SZ")))


class Collector:
    def __init__(self):
        os.makedirs(f"{SPOOL}/pods", exist_ok=True)
        self.state = read_json(f"{SPOOL}/state.json", {"export": None, "audit": {}, "gaps": []})
        if self.state.get("started_at") is None:
            self.state["started_at"] = STARTED_AT
        else:
            # The spool outlived a restart: anything written while this container was down was still read
            # from the files it left at its saved offsets, unless they were rotated away (see read_export).
            self.state.setdefault("restarts", []).append(STARTED_AT)

    def pod_dir(self, uid):
        return f"{SPOOL}/pods/{uid}"

    def meta(self, uid):
        return read_json(f"{self.pod_dir(uid)}/meta.json", None)

    def save_meta(self, uid, meta):
        os.makedirs(self.pod_dir(uid), exist_ok=True)
        write_json(f"{self.pod_dir(uid)}/meta.json", meta)

    def poll(self):
        pods = list_pods()
        now = time.time()
        if pods is None:
            self.node_gap("pod_listing_failed", now)
        else:
            self.track(pods, now)
        self.read_audit(now)
        self.read_export(now)
        self.expire(now)
        write_json(f"{SPOOL}/state.json", self.state)

    def node_gap(self, code, at, **fields):
        """A gap for every pod that is live now; kept on the node for pods first seen later too."""
        gaps = self.state["gaps"]
        if not gaps or gaps[-1].get("code") != code or at - gaps[-1].get("last", at) > 60:
            gaps.append({"code": code, "first": at, "last": at, **fields})
        else:
            gaps[-1]["last"] = at

    def track(self, pods, now):
        live = set()
        for pod in pods:
            view = pod_view(pod)
            uid = view["uid"]
            live.add(uid)
            meta = self.meta(uid)
            if meta is None:
                meta = {"pod": view, "first_seen": now, "loss_start": loss_counters(), "gone_at": None}
                meta["loss_end"] = None
                if view["phase"] != "Pending":
                    # First seen already running (the collector started late): the loss window misses its start.
                    meta["gaps"] = [{"code": "pod_seen_after_start", "at": now}]
            meta["pod"], meta["last_seen"] = view, now
            self.save_meta(uid, meta)
        for uid in os.listdir(f"{SPOOL}/pods"):
            meta = self.meta(uid)
            if meta is None or uid in live or meta.get("gone_at"):
                continue
            # Gone from the API. One more poll lets the export catch up with the pod's last events first.
            if now - meta["last_seen"] >= POLL_S:
                meta["gone_at"], meta["loss_end"] = now, loss_counters()
                self.save_meta(uid, meta)

    def read_audit(self, now):
        offsets = self.state["audit"]
        for uid in os.listdir(f"{SPOOL}/pods"):
            meta = self.meta(uid)
            # The kubelet keeps a deleted pod's logs briefly; read them for a while after it's gone for the last lines.
            if meta is None or (meta.get("gone_at") and now - meta["gone_at"] > 30):
                continue
            pod = meta["pod"]
            for container in AUDIT_CONTAINERS:
                pattern = f"{POD_LOGS}/{pod['namespace']}_{pod['name']}_{uid}/{container}/*.log"
                for path in sorted(glob.glob(pattern)):
                    offset = offsets.get(path, 0)
                    try:
                        size = os.path.getsize(path)
                        if size < offset:
                            # The kubelet rotated the log in place; what was past our offset is lost.
                            self.add_pod_gap(uid, "audit_log_rotated", path=path)
                            offset = 0
                        with open(path, "rb") as source:
                            source.seek(offset)
                            data = source.read()
                    except OSError:
                        continue
                    complete = data[: data.rfind(b"\n") + 1]
                    if complete:
                        with open(f"{self.pod_dir(uid)}/audit-{container}.log", "ab") as out:
                            out.write(complete)
                    offsets[path] = offset + len(complete)

    def add_pod_gap(self, uid, code, **fields):
        meta = self.meta(uid)
        if meta is not None:
            meta.setdefault("gaps", []).append({"code": code, "at": time.time(), **fields})
            self.save_meta(uid, meta)

    def read_export(self, now):
        """Read the export from the saved (inode, offset), finishing a rotated file before the current one."""
        tracked = self.state["export"]
        try:
            current = os.stat(EXPORT)
        except OSError:
            self.node_gap("tetragon_export_missing", now)
            return
        if tracked is None:
            # First start: read what Tetragon still retains, oldest first, so pods already running are covered.
            for path in sorted(glob.glob(EXPORT[: -len(".log")] + "-*.log"), key=os.path.getmtime):
                self.consume(path, 0)
            tracked = {"inode": current.st_ino, "offset": 0}
        if tracked["inode"] != current.st_ino:
            rotated = next(
                (p for p in glob.glob(EXPORT[: -len(".log")] + "*.log") if os.stat(p).st_ino == tracked["inode"]),
                None,
            )
            if rotated is None:
                self.node_gap("tetragon_export_rotated_unread", now)
            else:
                self.consume(rotated, tracked["offset"])
            tracked = {"inode": current.st_ino, "offset": 0}
        tracked["offset"] = self.consume(EXPORT, tracked["offset"])
        self.state["export"] = tracked

    def consume(self, path, offset):
        """Keep the tracked pods' events from ``path`` past ``offset``; return the offset after the last whole line.

        Streams the file: the export and its backups are far larger than the collector's memory.
        """
        needles = (f'"{NAMESPACE}"'.encode(), f'"{LABEL}"'.encode())
        batches, held = {}, 0
        try:
            with open(path, "rb") as source:
                source.seek(offset)
                for line in source:
                    if not line.endswith(b"\n"):
                        break  # Tetragon is still writing it.
                    offset += len(line)
                    if not all(needle in line for needle in needles):
                        continue
                    try:
                        event = json.loads(line)
                    except ValueError:
                        continue
                    body = next((value for key, value in event.items() if key.startswith("process_")), None)
                    pod = ((body or {}).get("process") or {}).get("pod") or {}
                    labels = pod.get("pod_labels") or {}
                    if pod.get("namespace") != NAMESPACE or LABEL not in labels or not pod.get("uid"):
                        continue
                    uid = pod["uid"]
                    event.pop("node_labels", None)
                    for process in (body.get("process"), body.get("parent")):
                        if process and process.get("pod"):
                            process["pod"] = {
                                "container": {"name": (process["pod"].get("container") or {}).get("name")}
                            }
                    batches.setdefault(uid, []).append(json.dumps(event, separators=(",", ":")).encode() + b"\n")
                    held += 1
                    if held >= 1000:
                        self.append_events(batches)
                        batches, held = {}, 0
        except OSError:
            pass
        self.append_events(batches)
        return offset

    def append_events(self, batches):
        for uid, lines in batches.items():
            os.makedirs(self.pod_dir(uid), exist_ok=True)
            with open(f"{self.pod_dir(uid)}/tetragon.jsonl", "ab") as out:
                out.writelines(lines)

    def expire(self, now):
        for uid in os.listdir(f"{SPOOL}/pods"):
            meta = self.meta(uid)
            if meta and meta.get("gone_at") and now - meta["gone_at"] > RETAIN_S:
                shutil.rmtree(self.pod_dir(uid), ignore_errors=True)
        self.state["audit"] = {path: offset for path, offset in self.state["audit"].items() if os.path.exists(path)}

    def evidence(self, job, since):
        pods = []
        for uid in sorted(os.listdir(f"{SPOOL}/pods")):
            meta = self.meta(uid)
            if (
                meta is None
                or meta["pod"]["labels"].get(LABEL) != job
                or created_epoch(meta["pod"]) < since - SINCE_SLACK_S
            ):
                continue
            directory = self.pod_dir(uid)
            pods.append(
                {
                    **meta,
                    # Gone, and polled twice since, so its last audit lines and kernel events have been read.
                    "complete": bool(meta.get("gone_at")) and time.time() - meta["gone_at"] >= 2 * POLL_S,
                    "loss": loss_delta(meta.get("loss_start"), meta.get("loss_end")),
                    "audit": {c: read_lines(f"{directory}/audit-{c}.log") for c in AUDIT_CONTAINERS},
                    "tetragon_events": [
                        json.loads(line)
                        for line in read_lines(f"{directory}/tetragon.jsonl")
                        if line.startswith("{") and line.endswith("}")
                    ],
                }
            )
        return {
            "schema": SCHEMA,
            "job": job,
            "since": since,
            "node": NODE,
            "namespace": NAMESPACE,
            "collector": {
                "started_at": self.state["started_at"],
                "restarts": self.state.get("restarts", []),
                "export": EXPORT,
                "audit_containers": AUDIT_CONTAINERS,
            },
            "node_gaps": self.state["gaps"],
            "pods": pods,
            "served_at": time.time(),
        }


def loss_delta(start, end):
    if start is None or end is None:
        return {"status": "unknown", "start": start, "end": end}
    delta = {name: end[name] - start[name] for name in LOSS_METRICS}
    if start.get(TETRAGON_START) != end.get(TETRAGON_START) or any(value < 0 for value in delta.values()):
        # Tetragon restarted while the pod ran.
        return {"status": "unknown", "start": start, "end": end, "reason": "tetragon_restarted"}
    return {"status": "possible" if any(delta.values()) else "none", "delta": delta}


def read_lines(path):
    try:
        with open(path, errors="replace") as handle:
            return [line for line in handle.read().splitlines() if line]
    except OSError:
        return []


def serve(collector, key, token):
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            url = urllib.parse.urlparse(self.path)
            if url.path == "/healthz":
                return self.reply(200, {"ok": True})
            supplied = (self.headers.get("Authorization") or "").removeprefix("Bearer ").encode()
            if not token or not hmac.compare_digest(supplied, token):
                return self.reply(401, {"error": "unauthorized"})
            match = re.fullmatch(r"/v1/jobs/([^/]+)/evidence", url.path)
            if not match:
                return self.reply(404, {"error": "not found"})
            since = float((urllib.parse.parse_qs(url.query).get("since") or ["0"])[0])
            with LOCK:
                evidence = collector.evidence(urllib.parse.unquote(match.group(1)), since)
            return self.reply(200, {"evidence": evidence, "signature": sign(key, evidence)})

        def reply(self, code, body):
            data = json.dumps(body).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, *args):
            pass

    ThreadingHTTPServer(("0.0.0.0", PORT), Handler).serve_forever()


def main():
    collector = Collector()
    threading.Thread(
        target=serve, args=(collector, read_secret(KEY_FILE), read_secret(TOKEN_FILE)), daemon=True
    ).start()
    while True:
        started = time.time()
        with LOCK:
            collector.poll()
        time.sleep(max(0.0, POLL_S - (time.time() - started)))


if __name__ == "__main__":
    main()
