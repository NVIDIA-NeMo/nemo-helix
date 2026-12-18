# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""The sandbox audit sidecar: records what the egress sidecar denied, outside the task's reach.

The extension runs this file with ``python3 -c`` in its own container beside ``sandbox``, so it needs
nothing but the standard library. ``egress`` posts each denial to a webhook on 127.0.0.1 that only
accepts the per-sandbox path the extension put in both containers' env (never in ``sandbox``'s).

Every record is one JSON line on stdout, the container log the extension's audit route serves:
``{"seq": n, "record": {...}, "mac": hex}``. With a key at ``KEY_PATH`` (a Secret mounted only here),
``mac`` is HMAC-SHA256 over the previous line's ``mac`` and this line's canonical ``seq`` and ``record``, so
anyone holding the key can tell an edited, reordered or truncated log. Without a key ``mac`` is null and the
start record says so.

Records: ``start``, ``policy`` (start and end), ``egress_deny``, ``rejected_post``, ``gap`` and ``complete``.
"""

import hashlib
import hmac
import json
import os
import signal
import sys
import threading
import time
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

KEY_PATH = "/var/run/nemo-sandbox-audit/key"
SANDBOX_ID = os.environ["NEMO_SANDBOX_AUDIT_SANDBOX_ID"]
TOKEN = os.environ["NEMO_SANDBOX_AUDIT_TOKEN"]
PORT = int(os.environ["NEMO_SANDBOX_AUDIT_PORT"])
EGRESS_API = os.environ["NEMO_SANDBOX_AUDIT_EGRESS_API"]
EGRESS_TOKEN = os.environ.get("NEMO_SANDBOX_AUDIT_EGRESS_TOKEN", "")
# egress posts small JSON events; anything larger is not one.
MAX_EVENT_BYTES = 65536

try:
    with open(KEY_PATH, "rb") as key_file:
        KEY = key_file.read().strip() or None
except OSError:
    KEY = None

LOCK = threading.Lock()
STATE = {"seq": 0, "mac": "", "counts": {"egress_deny": 0, "rejected_post": 0, "malformed_deny": 0}, "gaps": set()}


def emit(kind, **fields):
    """Write one chained record line."""
    with LOCK:
        record = {"kind": kind, "sandbox_id": SANDBOX_ID, "observed_at": time.time(), **fields}
        body = json.dumps({"seq": STATE["seq"], "record": record}, sort_keys=True, separators=(",", ":"))
        mac = hmac.new(KEY, (STATE["mac"] + body).encode(), hashlib.sha256).hexdigest() if KEY else None
        sys.stdout.write(json.dumps({"seq": STATE["seq"], "record": record, "mac": mac}, sort_keys=True) + "\n")
        sys.stdout.flush()
        STATE["seq"] += 1
        STATE["mac"] = mac or ""


def gap(code, **fields):
    STATE["gaps"].add(code)
    emit("gap", code=code, **fields)


def snapshot_policy(phase, attempts):
    """Record egress's policy; at start it may not be up yet, at the end it may already be stopping."""
    error = None
    for _ in range(attempts):
        try:
            request = urllib.request.Request(EGRESS_API + "/policy", headers={"OPENSANDBOX-EGRESS-AUTH": EGRESS_TOKEN})
            with urllib.request.urlopen(request, timeout=3) as response:
                emit("policy", phase=phase, policy=json.loads(response.read()))
                return
        except Exception as exc:
            error = type(exc).__name__
            time.sleep(1)
    gap(f"policy_{phase}_unavailable", error=error)


class Handler(BaseHTTPRequestHandler):
    def do_POST(self):
        raw = self.rfile.read(min(int(self.headers.get("Content-Length") or 0), MAX_EVENT_BYTES))
        if self.path != "/deny/" + TOKEN:
            STATE["counts"]["rejected_post"] += 1
            emit("rejected_post", bytes=len(raw))
            self.send_response(403)
            self.end_headers()
            return
        try:
            event = json.loads(raw)
        except ValueError:
            STATE["counts"]["malformed_deny"] += 1
            gap("egress_deny_malformed")
        else:
            STATE["counts"]["egress_deny"] += 1
            emit("egress_deny", event=event)
        self.send_response(204)
        self.end_headers()

    def log_message(self, *args):
        pass


def main():
    try:
        server = ThreadingHTTPServer(("127.0.0.1", PORT), Handler)
    except OSError as exc:
        server = None
        gap("deny_receiver_unavailable", error=type(exc).__name__)
    emit("start", receiver=server is not None, signed=KEY is not None)
    if server is not None:
        threading.Thread(target=server.serve_forever, daemon=True).start()
    threading.Thread(target=snapshot_policy, args=("start", 60), daemon=True).start()
    stopping = threading.Event()
    signal.signal(signal.SIGTERM, lambda *_: stopping.set())
    signal.signal(signal.SIGINT, lambda *_: stopping.set())
    stopping.wait()
    snapshot_policy("end", 3)
    emit("complete", counts=dict(STATE["counts"]), gaps=sorted(STATE["gaps"]))


if __name__ == "__main__":
    main()
