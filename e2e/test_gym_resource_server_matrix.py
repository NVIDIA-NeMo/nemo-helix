# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Manual Gym compatibility sweep. See e2e/README.md for the paired Kind runs."""

import hashlib
import json
import os
import subprocess
import time
import tomllib
from dataclasses import asdict
from pathlib import Path
from typing import Any

import pytest
from nemo_evals.jobs.agent_spec import GymAgentSource, GymRunnerTarget
from nemo_helix_plugin.client.client import NemoClient
from nemo_helix_plugin.jobs.client import JobsClient
from nhx.testing import short_unique_name
from nhx.testing.e2e import wait_for_platform_job

from e2e import test_evaluator_plugin as evaluator
from e2e.gym_matrix import Case, compare, routes, select, validate_bundle, write_report
from e2e.test_evaluator_plugin import (
    _chat_completion,
    _create_ready_mock_model,
    _download_agent_eval_bundle,
    _gym_task_payloads,
    _internal_model_route,
    _submit_agent_eval_job,
)
from e2e.utils import kube_target_from_env

if os.getenv("NHX_GYM_RUN_MATRIX") != "1":
    pytest.skip("manual Gym matrix", allow_module_level=True)

evaluator_client = evaluator.evaluator_client
evaluator_workspace = evaluator.evaluator_workspace

pytestmark = [pytest.mark.container_only, pytest.mark.gym_matrix, pytest.mark.timeout(1800)]
ROOT = Path(__file__).resolve().parents[1]
CASES = select(os.getenv("NHX_GYM_MATRIX_CASES", "pilot"))
SIDE = os.environ["NHX_GYM_MATRIX_SIDE"]
if SIDE not in ("baseline", "candidate") or not os.getenv("NHX_BASE_URL"):
    raise ValueError("Set NHX_BASE_URL and NHX_GYM_MATRIX_SIDE=baseline or candidate")
BASE = Path(os.environ["NHX_GYM_MATRIX_DIR"]).resolve()
IMAGE = os.environ["NHX_GYM_MATRIX_IMAGE"]


def _hash(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def _cluster_examples(context, namespace, spec, reader):
    # Use the same architecture and immutable image as the jobs, even on an ARM laptop.
    digest = IMAGE.partition("@")[2]
    if not digest.startswith("sha256:"):
        raise ValueError("Cluster example reader needs a digest-pinned task image")
    kubectl = ["kubectl", "--context", context, "-n", namespace]
    name = short_unique_name("gym-examples")
    pod = {
        "apiVersion": "v1",
        "kind": "Pod",
        "metadata": {"name": name},
        "spec": {
            "automountServiceAccountToken": False,
            "restartPolicy": "Never",
            "activeDeadlineSeconds": 480,
            "containers": [
                {
                    "name": "examples",
                    "image": IMAGE,
                    "command": ["/opt/gym-venv/bin/python", "-I", "-c", reader, json.dumps(spec)],
                    "securityContext": {
                        "runAsUser": 1000,
                        "runAsNonRoot": True,
                        "allowPrivilegeEscalation": False,
                        "capabilities": {"drop": ["ALL"]},
                        "seccompProfile": {"type": "RuntimeDefault"},
                    },
                    "resources": {
                        "requests": {"cpu": "100m", "memory": "128Mi"},
                        "limits": {"cpu": "1", "memory": "512Mi"},
                    },
                }
            ],
        },
    }
    subprocess.run([*kubectl, "create", "-f", "-"], input=json.dumps(pod), text=True, check=True, timeout=45)
    try:
        deadline = time.monotonic() + 480
        while time.monotonic() < deadline:
            phase = subprocess.check_output(
                [*kubectl, "get", "pod", name, "-o", "jsonpath={.status.phase}"], text=True, timeout=20
            )
            if phase in ("Succeeded", "Failed"):
                logs = subprocess.check_output([*kubectl, "logs", name], text=True, timeout=30)
                if phase == "Failed":
                    pytest.fail(logs[-2000:])
                return json.loads(logs), {digest}
            time.sleep(5)
        raise TimeoutError(f"Example reader timed out: {name}")
    finally:
        subprocess.run([*kubectl, "delete", "pod", name, "--wait=false"], check=True, timeout=30)


@pytest.fixture(scope="module")
def matrix(request):
    if getattr(request.config.option, "numprocesses", None):
        pytest.fail("Run the Gym matrix serially")
    context, namespace = kube_target_from_env()
    spec = {c.id: dict(**asdict(c), config=c.config) for c in CASES if not c.skip}
    reader = Path(__file__).with_name("gym_matrix_image.py").read_text()
    revision = os.getenv("NHX_GYM_MATRIX_REVISION")
    if revision:
        data, digests = _cluster_examples(context, namespace, spec, reader)
        # containerd can report the parent OCI index when the child was already cached.
        digests.add(os.environ["NHX_GYM_MATRIX_INDEX"])
        lock = tomllib.loads(
            subprocess.check_output(
                ["git", "show", revision + ":docker/locks/nhx-gym-tasks/uv.lock"], cwd=ROOT, text=True
            )
        )
    else:
        inspect = json.loads(subprocess.check_output(["docker", "image", "inspect", IMAGE], timeout=30))[0]
        data = json.loads(
            subprocess.check_output(
                [
                    "docker",
                    "run",
                    "--rm",
                    "-i",
                    "--network",
                    "none",
                    "--entrypoint",
                    "/opt/gym-venv/bin/python",
                    inspect["Id"],
                    "-I",
                    "-c",
                    reader,
                ],
                input=json.dumps(spec),
                text=True,
                timeout=90,
            )
        )
        digests = {inspect["Id"], *(ref.split("@")[-1] for ref in inspect.get("RepoDigests") or [])}
        lock = tomllib.loads((ROOT / "docker/locks/nhx-gym-tasks/uv.lock").read_text())
    (gym,) = [pkg for pkg in lock["package"] if pkg["name"] == "nemo-gym"]
    expected = gym["source"].get("git", gym["version"]).split("#")[-1]
    assert data["revision"] == expected
    data.update(
        context=context,
        namespace=namespace,
        helix=revision or subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT, text=True).strip(),
        digests=digests,
        models={},
    )
    directory = BASE / SIDE
    directory.mkdir(parents=True, exist_ok=True)
    identity = directory / "deployment.json"
    deployment = {"helix": data["helix"], "gym": expected, "image": IMAGE, "digests": sorted(digests)}
    if identity.exists():
        assert json.loads(identity.read_text()) == deployment, "Use a fresh directory for a new deployment"
    if SIDE == "candidate":
        original = json.loads((BASE / "baseline" / "deployment.json").read_text())
        assert original["gym"] != expected, "Both sides use the same Gym revision"

    for case in CASES:
        if case.skip:
            continue
        path = BASE / "baseline" / f"{case.id}.jsonl"
        row = data["cases"][case.id]["row"]
        if SIDE == "baseline" and (BASE / "candidate" / f"{case.id}.json").exists():
            pytest.fail(f"Candidate already compared for {case.id}. Use a fresh directory to replace its baseline.")
        if SIDE == "baseline" and not path.exists():
            path.write_text(row + "\n")
        if SIDE == "baseline":
            assert path.read_text() == row + "\n", "Choose a clean comparison directory"
        else:
            assert path.exists() and path.with_suffix(".json").exists(), f"Missing baseline for {case.id}"
            baseline = json.loads(path.with_suffix(".json").read_text())
            assert _hash(path.read_text().rstrip("\n")) == baseline["input_hash"], (
                f"Changed baseline input for {case.id}"
            )
    identity.write_text(json.dumps(deployment))
    yield data
    write_report(BASE)


def _pod_digest(matrix, workspace, job_name):
    selector = f"nhx.nvidia.com/job_workspace_id={workspace},nhx.nvidia.com/job_id={job_name},nhx.nvidia.com/job_step_name=agent-evaluate"
    deadline = time.monotonic() + 180
    while time.monotonic() < deadline:
        pods = json.loads(
            subprocess.check_output(
                [
                    "kubectl",
                    "--context",
                    matrix["context"],
                    "-n",
                    matrix["namespace"],
                    "get",
                    "pods",
                    "-l",
                    selector,
                    "-o",
                    "json",
                ],
                timeout=15,
            )
        )
        for pod in pods["items"]:
            names = {c["name"] for c in pod["spec"]["containers"] if c["image"] == IMAGE}
            assert names, f"Expected a colocated task using {IMAGE}"
            for status in pod["status"].get("containerStatuses", []):
                if status["name"] in names and status.get("imageID"):
                    digest = status["imageID"].split("@")[-1].split("://")[-1]
                    assert digest in matrix["digests"], f"Unexpected pod image {digest}"
                    return digest
        time.sleep(3)
    raise TimeoutError(f"No running Gym task image observed for {job_name}")


def _model(client, workspace, matrix, body):
    key = _hash(json.dumps(body, sort_keys=True))
    if key not in matrix["models"]:
        name = short_unique_name("gym-matrix")
        try:
            _create_ready_mock_model(client, workspace=workspace, name=name, mock_response_body=body)
        except pytest.skip.Exception as exc:
            pytest.fail(str(exc))
        matrix["models"][key] = (_internal_model_route(workspace, name), name)
    return matrix["models"][key]


@pytest.mark.parametrize(
    "case", [pytest.param(c, id=c.id, marks=pytest.mark.skip(reason=c.skip) if c.skip else ()) for c in CASES]
)
def test_gym_pair(
    case: Case,
    request: pytest.FixtureRequest,
    matrix,
    client: NemoClient,
    evaluator_client: NemoClient,
    evaluator_workspace: str,
    tmp_path: Path,
):
    info = matrix["cases"][case.id]
    row = (BASE / "baseline" / f"{case.id}.jsonl").read_text().rstrip("\n")
    record: dict[str, Any] = dict(
        case=case.id,
        side=SIDE,
        helix=matrix["helix"],
        gym=matrix["revision"],
        component=info["component"],
        relay=info["relay"],
        input_hash=_hash(row),
        image_row_changed=row != info["row"],
        status="failed",
        stage="setup",
    )
    started = time.monotonic()
    job_name = None
    jobs = JobsClient.from_client(evaluator_client)
    workspace = evaluator_workspace
    done = False
    try:
        policy_body: Any = _chat_completion(case.reply)
        if case.reply == "tool":
            action = json.loads(row)["expected_action"]
            call = {
                "id": "call_matrix",
                "type": "function",
                "function": {"name": action["name"], "arguments": action["arguments"]},
            }
            policy_body["choices"] = [
                {
                    "index": 0,
                    "message": {"role": "assistant", "content": None, "tool_calls": [call]},
                    "finish_reason": "tool_calls",
                }
            ]
        judge_body = _chat_completion(case.judge)
        record["mock_hash"] = _hash(json.dumps([policy_body, judge_body], sort_keys=True))
        policy = _model(client, workspace, matrix, policy_body)
        judge = (
            _model(client, workspace, matrix, judge_body)
            if case.models or case.server == "frontierscience_judge"
            else policy
        )
        target = GymRunnerTarget(
            source=GymAgentSource(component=case.instance, config=case.config),
            resources_server=case.selector or case.server,
            bind_resources_server=False,
            hydra_params=routes(case, policy, judge),
            num_repeats=1,
            concurrency=1,
            startup_timeout_s=600,
            collection_timeout_s=120,
        )
        (task,) = _gym_task_payloads(1, [row.encode()])
        record.update(task_id=task["id"], stage="submit")
        job_name = _submit_agent_eval_job(
            evaluator_client, workspace, {"tasks": [task], "target": target.model_dump(mode="json")}
        )
        # Register separately so deletion runs even when cancellation or artifact writing fails.
        request.addfinalizer(lambda: jobs.delete_job(workspace=workspace, name=job_name))

        def cancel_unfinished():
            if not done:
                jobs.cancel_job(workspace=workspace, name=job_name)

        request.addfinalizer(cancel_unfinished)
        record.update(job_name=job_name, stage="image")
        record["digest"] = _pod_digest(matrix, workspace, job_name)
        record["stage"] = "execution"
        job = wait_for_platform_job(
            evaluator_client, job_name, workspace, timeout=840, image_pull_timeout=120, poll_interval=5
        )
        done = True
        assert job.status.lower() == "completed", job.status
        record["stage"] = "results"
        bundle = _download_agent_eval_bundle(evaluator_client, workspace, job_name, tmp_path)
        record["reward"] = validate_bundle(case, str(task["id"]), bundle)
        record.update(status="passed", stage="complete")
    except Exception as exc:
        if job_name:
            try:
                logs = jobs.list_job_logs(
                    workspace=workspace, name=job_name, query_params={"tail": 20, "limit": 20}
                ).items()
                exc.add_note(
                    "\n".join(
                        line.message
                        for line in logs
                        if not any(
                            k in line.message.lower() for k in ("key", "token", "secret", "authorization", "password")
                        )
                    )[-3000:]
                )
            except Exception as diagnostic:
                exc.add_note(f"Logs unavailable: {type(diagnostic).__name__}")
        raise
    finally:
        record["seconds"] = round(time.monotonic() - started, 2)
        if SIDE == "candidate":
            baseline = json.loads((BASE / "baseline" / f"{case.id}.json").read_text())
            record["comparison"] = compare(case, baseline, record)
        directory = BASE / SIDE
        with (directory / "attempts.jsonl").open("a") as stream:
            print(json.dumps(record), file=stream)
        (directory / f"{case.id}.json").write_text(json.dumps(record, indent=2))
    if SIDE == "candidate":
        assert record["comparison"] == "matched", record["comparison"]
