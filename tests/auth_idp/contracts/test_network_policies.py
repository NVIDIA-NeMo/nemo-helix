# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import json
import subprocess
import time
import uuid
from pathlib import Path

import pytest
from nemo_helix_plugin.jobs.client import JobsClient
from nemo_helix_plugin.jobs.types import CreateHelixJobRequest
from nhx.testing import grant_workspace_role
from nhx.testing.e2e import wait_for_platform_job

from tests.auth_idp.common import managed_workload_workspace_get_command, nhx_api_image, require_capability

pytestmark = [
    pytest.mark.auth_idp,
    pytest.mark.auth_idp_runtime,
    pytest.mark.e2e,
]

EXPECTED_NETWORK_POLICIES = (
    "nemo-helix-api-ingress",
    "nemo-helix-envoy-ingress",
    "nemo-helix-jobs-egress",
    "nemo-helix-deployments-ingress",
    "nemo-helix-deployments-egress",
    "nemo-helix-deployments-fabric-agents-ingress",
)

PROBE_TIMEOUT_SECONDS = 120.0
PROBE_POLL_INTERVAL_SECONDS = 2.0


def _kubectl_base(auth_idp_runtime) -> tuple[list[str], str]:
    context = getattr(auth_idp_runtime, "context", None)
    port_forward = getattr(context, "port_forward", None)
    if port_forward is None:
        pytest.skip("Kubernetes NetworkPolicy contract requires a Kubernetes deployment context")

    command = ["kubectl"]
    kubeconfig = Path(port_forward.pid_file).parent / "kubeconfig.yaml"
    if kubeconfig.is_file():
        command.extend(["--kubeconfig", str(kubeconfig)])
    command.extend(["--context", port_forward.kubernetes_context, "-n", port_forward.namespace])
    return command, port_forward.namespace


def _kubectl(base: list[str], *args: str, input_text: str | None = None, check: bool = True) -> str:
    completed = subprocess.run(
        [*base, *args],
        input=input_text,
        text=True,
        capture_output=True,
        timeout=60,
        check=False,
    )
    if check and completed.returncode != 0:
        raise AssertionError(
            f"kubectl {' '.join(args)} failed (rc={completed.returncode}): {completed.stdout}\n{completed.stderr}"
        )
    return completed.stdout


def _probe_blocked_python_script(namespace: str) -> str:
    return (
        "import socket, sys\n"
        f"targets = [('nemo-helix-api.{namespace}.svc.cluster.local', 8080), "
        f"('nemo-helix-envoy.{namespace}.svc.cluster.local', 8080)]\n"
        "for host, port in targets:\n"
        "    resolved = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)\n"
        "    assert resolved, f'DNS failed for {host}:{port}'\n"
        "    try:\n"
        "        with socket.create_connection((host, port), timeout=5):\n"
        "            print(f'UNEXPECTED_CONNECT:{host}:{port}', flush=True)\n"
        "            sys.exit(1)\n"
        "    except TimeoutError:\n"
        "        print(f'BLOCKED_TIMEOUT:{host}:{port}', flush=True)\n"
        "    except OSError as exc:\n"
        "        print(f'UNEXPECTED_OSERROR:{host}:{port}:{exc!r}', flush=True)\n"
        "        sys.exit(2)\n"
    )


def _pod_manifest(name: str, labels: dict[str, str], script: str) -> dict[str, object]:
    return {
        "apiVersion": "v1",
        "kind": "Pod",
        "metadata": {
            "name": name,
            "labels": labels,
        },
        "spec": {
            "restartPolicy": "Never",
            "containers": [
                {
                    "name": "probe",
                    "image": nhx_api_image(),
                    "imagePullPolicy": "IfNotPresent",
                    "command": ["python", "-c", script],
                }
            ],
        },
    }


def _wait_for_pod_terminal_phase(base: list[str], pod_name: str, timeout: float = PROBE_TIMEOUT_SECONDS) -> str:
    deadline = time.monotonic() + timeout
    last_phase = ""
    while time.monotonic() < deadline:
        phase = _kubectl(base, "get", "pod", pod_name, "-o", "jsonpath={.status.phase}").strip()
        last_phase = phase
        if phase in {"Succeeded", "Failed"}:
            return phase
        time.sleep(PROBE_POLL_INTERVAL_SECONDS)
    logs = _kubectl(base, "logs", pod_name, check=False)
    raise AssertionError(f"Pod {pod_name} did not finish within {timeout}s (last phase={last_phase!r}):\n{logs}")


def _wait_for_job_log_messages(
    client,
    job_name: str,
    workspace: str,
    expected_messages: tuple[str, ...],
    timeout: float = 240.0,
    poll_interval: float = 1.0,
) -> list[str]:
    deadline = time.monotonic() + timeout
    jobs_client = JobsClient.from_client(client)
    messages: list[str] = []
    while time.monotonic() < deadline:
        page = jobs_client.list_job_logs(workspace=workspace, name=job_name).page()
        messages = [log.message for log in page.items]
        if all(any(expected in message for message in messages) for expected in expected_messages):
            return messages
        time.sleep(poll_interval)
    missing = [expected for expected in expected_messages if not any(expected in message for message in messages)]
    raise AssertionError(
        f"Job {job_name} logs missing expected messages after {timeout:.0f}s: {missing}. Got {len(messages)} logs."
    )


def test_network_policies_are_installed_and_block_direct_api_from_managed_job(
    auth_idp_case,
    auth_idp_runtime,
    auth_idp_workspace,
):
    require_capability(auth_idp_case, "network_policies")
    require_capability(auth_idp_case, "workspace_rbac")
    require_capability(auth_idp_case, "workload_job")
    require_capability(auth_idp_case, "managed_workload_job_obo")

    kubectl_base, namespace = _kubectl_base(auth_idp_runtime)
    policies_output = _kubectl(kubectl_base, "get", "networkpolicy", "-o", "jsonpath={.items[*].metadata.name}")
    installed_policies = set(policies_output.split())
    missing = set(EXPECTED_NETWORK_POLICIES) - installed_policies
    assert not missing, f"Missing expected NetworkPolicies in {namespace}: {sorted(missing)}"

    e2e_setup_client = auth_idp_runtime.e2e_setup_client()
    for principal in auth_idp_runtime.workload_role_principals():
        grant_workspace_role(
            e2e_setup_client,
            workspace=auth_idp_workspace,
            principal=principal,
            roles=["Viewer", "Editor"],
        )

    direct_api_check = (
        "set -e\n"
        "python - <<'PY'\n"
        "import socket, sys\n"
        f"host = 'nemo-helix-api.{namespace}.svc.cluster.local'\n"
        "socket.getaddrinfo(host, 8080, type=socket.SOCK_STREAM)\n"
        "try:\n"
        "    with socket.create_connection((host, 8080), timeout=5):\n"
        "        print('DIRECT_API_UNEXPECTEDLY_REACHABLE', flush=True)\n"
        "        sys.exit(1)\n"
        "except TimeoutError:\n"
        "    print('DIRECT_API_BLOCKED_BY_NETPOL', flush=True)\n"
        "PY"
    )
    command = f"{direct_api_check}\n{managed_workload_workspace_get_command()}"

    job = (
        JobsClient.from_client(auth_idp_runtime.workload_provider_client())
        .create_job(
            workspace=auth_idp_workspace,
            body=CreateHelixJobRequest(
                source=f"{auth_idp_case.id}-netpol-job",
                spec={"test": "network-policies-managed-job"},
                platform_spec={
                    "steps": [
                        {
                            "name": "netpol-workload-check",
                            "executor": {
                                "provider": "cpu",
                                "profile": "workload",
                                "container": {
                                    "image": nhx_api_image(),
                                    "entrypoint": ["sh", "-c"],
                                    "command": [command],
                                },
                            },
                            "config": {
                                "workspace": auth_idp_workspace,
                            },
                        }
                    ]
                },
            ),
        )
        .data()
    )

    completed_job = wait_for_platform_job(e2e_setup_client, job.name, auth_idp_workspace, timeout=240)
    assert completed_job.status == "completed"

    _wait_for_job_log_messages(
        e2e_setup_client,
        job.name,
        auth_idp_workspace,
        expected_messages=(
            "DIRECT_API_BLOCKED_BY_NETPOL",
            f"Successfully retrieved workspace: {auth_idp_workspace}",
        ),
        timeout=240,
    )


def test_network_policies_block_unlabelled_plain_model_server_and_sandbox_pods(
    auth_idp_case,
    auth_idp_runtime,
):
    require_capability(auth_idp_case, "network_policies")

    kubectl_base, namespace = _kubectl_base(auth_idp_runtime)
    suffix = uuid.uuid4().hex[:8]
    script = _probe_blocked_python_script(namespace)
    probes = [
        (
            f"nhx-np-unlabelled-{suffix}",
            {"app": "nhx-np-auth-idp-probe"},
        ),
        (
            f"nhx-np-model-server-{suffix}",
            {
                "managed-by": "nemo-deployments",
                "nhx.nvidia.com/managed-by": "models-controller",
                "nhx.nvidia.com/models-role": "server",
            },
        ),
        (
            f"nhx-np-sandbox-{suffix}",
            {"opensandbox.io/id": f"nhx-np-probe-{suffix}"},
        ),
    ]

    try:
        for pod_name, labels in probes:
            manifest = _pod_manifest(pod_name, labels, script)
            _kubectl(kubectl_base, "apply", "-f", "-", input_text=json.dumps(manifest))

        for pod_name, _labels in probes:
            phase = _wait_for_pod_terminal_phase(kubectl_base, pod_name)
            logs = _kubectl(kubectl_base, "logs", pod_name, check=False)
            assert phase == "Succeeded", f"Probe pod {pod_name} did not confirm NetworkPolicy blocks:\n{logs}"
            assert f"BLOCKED_TIMEOUT:nemo-helix-api.{namespace}.svc.cluster.local:8080" in logs
            assert f"BLOCKED_TIMEOUT:nemo-helix-envoy.{namespace}.svc.cluster.local:8080" in logs
    finally:
        for pod_name, _labels in probes:
            _kubectl(kubectl_base, "delete", "pod", pod_name, "--ignore-not-found=true", "--wait=false", check=False)
