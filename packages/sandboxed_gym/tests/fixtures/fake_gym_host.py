# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""A stand-in for the Gym host, run as a real process by the mailbox and sandbox-backend provider tests.

``GET`` answers ready. ``POST`` echoes the examples it was sent, along with what the host can see of its
environment, so tests can check what reached it. Behavior is set with environment variables:

- ``FAKE_HOST_MODE=crash``: print ``FAKE_CRASH_OUTPUT`` and exit at once, as a host whose bootstrap fails.
- ``FAKE_STARTUP_S``: seconds to wait before listening, as the real host does while it sets up Gym.
- ``FAKE_PADDING``: extra response bytes, to test large responses.
"""

import hashlib
import json
import os
import sys
import time
from http.server import BaseHTTPRequestHandler, HTTPServer

if os.environ.get("FAKE_HOST_MODE") == "crash":
    # The test picks the output, such as a line with a synthetic secret in it, as a real host's traceback or
    # config dump might print, to check that it's masked.
    print(os.environ.get("FAKE_CRASH_OUTPUT", "fake host: bootstrap exploded"), flush=True)
    sys.exit(3)

time.sleep(float(os.environ.get("FAKE_STARTUP_S", "1.0")))
rollouts = 0


class Handler(BaseHTTPRequestHandler):
    """Answers ``/health`` and ``/rollouts/run``."""

    def _send(self, status: int, payload: dict) -> None:
        """Write a JSON response."""
        body = json.dumps(payload).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:  # noqa: N802 - http.server's naming.
        """Report ready."""
        self._send(200, {"status": "ready"})

    def do_POST(self) -> None:  # noqa: N802 - http.server's naming.
        """Echo the examples, with what the host sees of its environment."""
        global rollouts
        rollouts += 1
        examples = json.loads(self.rfile.read(int(self.headers["Content-Length"])))["examples"]
        environment = os.environ.get("NHX_ENVIRONMENT_PATH")
        self._send(
            200,
            {
                "results": [{"echo": example} for example in examples],
                "rollouts_seen": rollouts,
                "job_id": os.environ.get("NHX_JOB_ID"),
                # A hash, so the secret itself never appears in test output.
                "secret_sha256": hashlib.sha256(os.environ.get("FAKE_SECRET", "").encode()).hexdigest(),
                "home": os.environ.get("HOME"),
                "ca_bundles": {
                    name: os.environ.get(name)
                    for name in ("SSL_CERT_FILE", "REQUESTS_CA_BUNDLE", "CURL_CA_BUNDLE", "NODE_EXTRA_CA_CERTS")
                },
                "broker": [
                    os.environ.get(name)
                    for name in (
                        "NHX_BROKER_URL",
                        "NEMO_GYM_SANDBOX_BROKER_URL",
                        "NHX_BROKER_TOKEN",
                        "NEMO_GYM_SANDBOX_BROKER_TOKEN",
                    )
                ],
                "environment": sorted(os.listdir(environment)) if environment else None,
                "padding": "x" * int(os.environ.get("FAKE_PADDING", "0")),
            },
        )

    def log_message(self, format: str, *args: object) -> None:  # noqa: A002 - http.server's signature.
        """Stay quiet."""


HTTPServer(("127.0.0.1", int(os.environ["NHX_RUNTIME_HTTP_PORT"])), Handler).serve_forever()
