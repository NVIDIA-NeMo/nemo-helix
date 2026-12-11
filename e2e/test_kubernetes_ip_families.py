# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Literal-address checks on the policy-enforcing kind cluster; DNS alone cannot verify a family."""

import ipaddress
import json
import os
import subprocess
import time
import uuid

import pytest

pytestmark = [
    pytest.mark.platform("kubernetes"),
    pytest.mark.full_e2e,
    pytest.mark.skipif(not os.environ.get("KIND_IP_FAMILY"), reason="requires the IP-family kind profile"),
]


def kubectl(*args: str) -> str:
    command = ["kubectl", "--context", os.environ["KUBE_CONTEXT"], "-n", "nemo-helix", *args]
    return subprocess.run(command, check=True, stdout=subprocess.PIPE, text=True, timeout=180).stdout.strip()


@pytest.fixture(scope="module")
def probe():
    pod = f"family-probe-{uuid.uuid4().hex[:8]}"
    kubectl(
        "run",
        pod,
        "--restart=Never",
        "--image=docker.io/library/python:3.12-alpine",
        "--labels=nhx.nvidia.com/ip-family-probe=true,app.kubernetes.io/name=nemo-helix,app.kubernetes.io/instance=nemo-helix",
        "--command",
        "--",
        "sleep",
        "1800",
    )
    try:
        kubectl("wait", "--for=condition=Ready", f"pod/{pod}", "--timeout=2m")
        yield pod
    finally:
        kubectl("delete", "pod", pod, "--ignore-not-found", "--wait=false")


def service_ips(name: str) -> list[str]:
    ips = json.loads(kubectl("get", "svc", name, "-o", "json"))["spec"]["clusterIPs"]
    expected_version = {"ipv4": 4, "ipv6": 6}[os.environ["KIND_IP_FAMILY"]]
    assert {ipaddress.ip_address(ip).version for ip in ips} == {expected_version}
    return ips


@pytest.mark.parametrize("service", ["nemo-helix-api", "nemo-helix-envoy"])
def test_service_readiness_on_each_address(probe, service):
    for ip in service_ips(service):
        kubectl(
            "exec",
            probe,
            "--",
            "python",
            "-c",
            """
import http.client, json, sys
conn = http.client.HTTPConnection(sys.argv[1], 8080, timeout=5)
conn.request('GET', '/health/ready')
response = conn.getresponse()
assert response.status == 200 and json.load(response)['status'] == 'ready'
""",
            ip,
        )


def test_managed_job_egress_blocks_postgres(probe):
    service = service_ips("nemo-helix-postgres")
    pod = json.loads(kubectl("get", "pod", "nemo-helix-postgres-0", "-o", "json"))
    pod_ips = [address["ip"] for address in pod["status"]["podIPs"]]
    assert {ipaddress.ip_address(ip).version for ip in pod_ips} == {ipaddress.ip_address(ip).version for ip in service}
    targets = service + pod_ips

    def wait_for_access(allowed: bool):
        # Only a socket refusal/timeout counts as a denial, never a kubectl/exec failure.
        deadline = time.monotonic() + 45
        while True:
            results = json.loads(
                kubectl(
                    "exec",
                    probe,
                    "--",
                    "python",
                    "-c",
                    """
import json, socket, sys
results = []
for host in sys.argv[1:]:
    try:
        socket.create_connection((host, 5432), timeout=2).close()
    except (TimeoutError, ConnectionRefusedError):
        results.append(False)
    else:
        results.append(True)
print(json.dumps(results))
""",
                    *targets,
                )
            )
            if results == [allowed] * len(targets):
                return
            assert time.monotonic() < deadline, (targets, results, allowed)
            time.sleep(1)

    wait_for_access(True)
    kubectl("label", "pod", probe, "app=nemo-job", "nhx.nvidia.com/managed_by=jobs-controller")
    wait_for_access(False)
    kubectl("label", "pod", probe, "app-", "nhx.nvidia.com/managed_by-")
    wait_for_access(True)
