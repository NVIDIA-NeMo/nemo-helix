# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Render, deploy or smoke-test two isolated, mock-only Gym releases."""

import argparse
import io
import json
import os
import re
import select
import subprocess
import sys
import tarfile
import tempfile
import time
import urllib.request
from contextlib import contextmanager
from functools import cache
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[3]
RELEASE = "nemo-helix"
OWNER = "nhx.nvidia.com/gym-matrix"


def output(*args: str) -> str:
    return subprocess.check_output(args, text=True, timeout=90, cwd=ROOT).strip()


@cache
def digests(image: str) -> tuple[str, str]:
    index = json.loads(output("docker", "buildx", "imagetools", "inspect", "--format", "{{json .Manifest}}", image))
    (manifest,) = [
        m for m in index["manifests"] if m["platform"]["os"] == "linux" and m["platform"]["architecture"] == "amd64"
    ]
    return manifest["digest"], index["digest"]


def settings(registry, sha, storage, database):
    api = {"repository": registry + "/nhx-api", "tag": sha + "@" + digests(f"{registry}/nhx-api:{sha}")[0]}
    task = f"{registry}/nhx-gym-tasks@" + digests(f"{registry}/nhx-gym-tasks:{sha}")[0]
    return {
        "fullnameOverride": RELEASE,
        "existingSecret": "",
        "ngcAPIKey": "mock-only",
        "api": {"image": api, "podSecurityContext": {"fsGroup": 1000, "fsGroupChangePolicy": "OnRootMismatch"}},
        "core": {"image": api, "storage": {"storageClass": storage, "size": "20Gi", "accessModes": ["ReadWriteMany"]}},
        "postgresql": {"persistence": {"storageClass": database, "size": "50Gi"}},
        "clickhouse": {"persistence": {"enabled": False}},
        "ingress": {"enabled": False},
        "httpRoute": {"enabled": False},
        "multinodeNetworking": {"aws": {"enabled": False}, "oci": {"enabled": False}},
        "platformConfig": {
            "auth": {"enabled": False},
            "platform": {"image_registry": registry, "image_tag": sha},
            "inference_gateway": {"mock_provider_prefix": "igw-mock-"},
            "evals": {"sandboxed_gym_default": False, "gym_tasks_image": task},
        },
    }


def namespace(context, ns, side, create):
    cmd = ["kubectl", "--context", context]
    existing = output(*cmd, "get", "namespace", ns, "--ignore-not-found", "-o", "json")
    if not existing and create:
        body = {"apiVersion": "v1", "kind": "Namespace", "metadata": {"name": ns, "labels": {OWNER: side}}}
        subprocess.run([*cmd, "create", "-f", "-"], input=json.dumps(body), text=True, check=True)
    elif not existing or json.loads(existing)["metadata"].get("labels", {}).get(OWNER) != side:
        raise SystemExit(f"Expected a dedicated matrix namespace: {ns}")


def prepare(args, side, directory):
    sha = output("git", "rev-parse", "--verify", "--end-of-options", getattr(args, side) + "^{commit}")
    ns = f"{args.prefix}-gym-matrix-{side}"
    values = settings(args.registry, sha, args.storage_class, args.database_class)
    print(f"{side} {ns} {sha} {values['platformConfig']['evals']['gym_tasks_image']}", flush=True)
    root = directory / side
    root.mkdir()
    archive = subprocess.check_output(["git", "archive", sha, "k8s/helm"], cwd=ROOT)
    with tarfile.open(fileobj=io.BytesIO(archive)) as tar:
        tar.extractall(root, filter="data")
    chart = root / "k8s/helm"
    meta = chart / "Chart.yaml"
    meta.write_text(re.sub(r"(?m)^appVersion:.*$", f'appVersion: "{sha}"', meta.read_text()))
    overlay = root / "values.json"
    overlay.write_text(json.dumps(values))
    config = [str(chart), "-f", str(overlay)]
    output("helm", "lint", *config)
    rendered = output("helm", "template", RELEASE, *config, "-n", ns)
    for required in (values["platformConfig"]["evals"]["gym_tasks_image"], "igw-mock-", values["api"]["image"]["tag"]):
        if required not in rendered:
            raise SystemExit(f"Missing from rendered Helm configuration: {required}")
    return ns, sha, values, config


def deploy(context, ns, config, dry):
    cmd = ["helm", "upgrade", "--install", RELEASE, *config, "--kube-context", context, "-n", ns, "--timeout", "15m"]
    if dry:
        subprocess.run([*cmd, "--dry-run=server", "--hide-secret"], check=True, stdout=subprocess.DEVNULL)
    else:
        subprocess.run([*cmd, "--wait", "--wait-for-jobs"], check=True, stdout=subprocess.DEVNULL)


def verify(context, ns, values):
    kubectl = ["kubectl", "--context", context, "-n", ns]
    api = values["api"]["image"]
    expected = api["repository"] + ":" + api["tag"]
    for name in ("nemo-helix-api", "nemo-helix-core-controller"):
        output(*kubectl, "rollout", "status", "deployment/" + name, "--timeout=60s")
        actual = json.loads(output(*kubectl, "get", "deployment", name, "-o", "json"))
        if actual["spec"]["template"]["spec"]["containers"][0]["image"] != expected:
            raise SystemExit(f"Unexpected image in {ns}/{name}")
    deployed = json.loads(output("helm", "--kube-context", context, "-n", ns, "get", "values", RELEASE, "-o", "json"))
    if deployed["platformConfig"] != values["platformConfig"]:
        raise SystemExit(f"Unexpected platform settings in {ns}")
    config = json.loads(output(*kubectl, "get", "configmap", "nemo-helix-config", "-o", "json"))
    live = yaml.safe_load(config["data"]["config.yaml"])
    for section in ("evals", "inference_gateway"):
        for key, value in values["platformConfig"][section].items():
            if live[section].get(key) != value:
                raise SystemExit(f"Unexpected live {section}.{key} in {ns}")
    ids = digests(expected.split("@")[0])
    pods = json.loads(output(*kubectl, "get", "pods", "-o", "json"))["items"]
    for container in ("nhx-api", "nhx-core"):
        observed = [
            c["imageID"].split("@")[-1]
            for pod in pods
            if not pod["metadata"].get("deletionTimestamp")
            for c in pod["status"].get("containerStatuses", [])
            if c["name"] == container and c["ready"]
        ]
        if not observed or not set(observed).issubset(ids):
            raise SystemExit(f"Unexpected {container} image IDs in {ns}: {observed}")
        print(f"{ns} {container}: {observed}", flush=True)
    print(f"Verified {ns} API, controller and mock configuration", flush=True)


@contextmanager
def forward(kubectl):
    # Let kubectl reserve a fresh loopback port so an old forward cannot receive a job.
    proc = subprocess.Popen(
        [*kubectl, "port-forward", "--address=127.0.0.1", "service/nemo-helix-api", ":8080"],
        stdout=subprocess.PIPE,
        text=True,
    )
    try:
        assert proc.stdout
        if not select.select([proc.stdout], [], [], 45)[0]:
            raise TimeoutError("Timed out forwarding the API service")
        match = re.search(r"127\.0\.0\.1:(\d+)", proc.stdout.readline())
        if not match:
            raise RuntimeError("Could not establish API forward")
        url = "http://127.0.0.1:" + match[1]
        with urllib.request.urlopen(url + "/health/ready", timeout=20) as response:
            if response.status != 200:
                raise RuntimeError("API is not ready")
        yield url
    finally:
        proc.terminate()
        proc.wait(timeout=10)


def run_side(args, side, ns, sha, values):
    env = os.environ.copy()
    for key in (
        "NHX_ACCESS_TOKEN",
        "NHX_E2E_ACCESS_TOKEN",
        "NHX_E2E_CLUSTER_URL",
        "PYTEST_ADDOPTS",
        "NHX_E2E_GYM_POLICY_ROUTE",
        "NHX_E2E_GYM_POLICY_MODEL",
        "NHX_E2E_GYM_POLICY_API_KEY_SECRET",
    ):
        env.pop(key, None)
    with forward(["kubectl", "--context", args.context, "-n", ns]) as url:
        env.update(
            NHX_BASE_URL=url,
            NHX_GYM_MATRIX_INDEX=digests(f"{args.registry}/nhx-gym-tasks:{sha}")[1],
            NHX_E2E_INTERNAL_BASE_URL=f"http://nemo-helix-api.{ns}.svc.cluster.local:8080",
            NHX_E2E_KUBE_CONTEXT=args.context,
            NHX_E2E_KUBE_NAMESPACE=ns,
            NHX_GYM_RUN_MATRIX="1",
            NHX_GYM_MATRIX_SIDE=side,
            NHX_GYM_MATRIX_CASES=args.cases,
            NHX_GYM_MATRIX_DIR=str(args.results.resolve()),
            NHX_GYM_MATRIX_REVISION=sha,
            NHX_GYM_MATRIX_IMAGE=values["platformConfig"]["evals"]["gym_tasks_image"],
        )
        return subprocess.run(
            [
                sys.executable,
                "-m",
                "pytest",
                "--run-e2e",
                "-p",
                "no:rerunfailures",
                "-m",
                "gym_matrix",
                "--no-cov",
                "-ra",
                "--junitxml",
                str(args.results.resolve() / f"{side}-{time.time_ns()}.xml"),
                "e2e/test_gym_resource_server_matrix.py",
            ],
            env=env,
            cwd=ROOT,
            check=False,
        ).returncode


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=["check", "deploy", "verify", "run"])
    for arg in ("context", "prefix", "baseline", "candidate", "storage-class"):
        parser.add_argument("--" + arg, required=True)
    parser.add_argument("--registry", default="ghcr.io/nvidia-nemo/nemo-helix")
    parser.add_argument("--database-class", default="")
    parser.add_argument("--results", type=Path)
    parser.add_argument("--cases", default="gpqa_diamond")
    args = parser.parse_args(argv)
    if args.action == "run":
        if not args.results:
            parser.error("run requires --results DIR")
        if any((args.results / side).exists() for side in ("baseline", "candidate")):
            parser.error("Use a fresh results directory for each paired run")
        args.results.mkdir(parents=True, exist_ok=True)
    if not re.fullmatch("[a-z0-9][a-z0-9-]{0,39}", args.prefix):
        parser.error("Use a short DNS-safe namespace prefix")
    with tempfile.TemporaryDirectory() as tmp:
        sides = {side: prepare(args, side, Path(tmp)) for side in ("baseline", "candidate")}
        if sides["baseline"][1] == sides["candidate"][1]:
            parser.error("Use two different revisions")
        if args.action == "check":
            return
        for side, (ns, _, _, _) in sides.items():
            namespace(args.context, ns, side, args.action == "deploy")
        if args.action == "deploy":
            for ns, _, _, config in sides.values():
                deploy(args.context, ns, config, True)
        for ns, sha, values, config in sides.values():
            if args.action == "deploy":
                deploy(args.context, ns, config, False)
            verify(args.context, ns, values)
        if args.action == "run":
            results = [run_side(args, side, ns, sha, values) for side, (ns, sha, values, _) in sides.items()]
            raise SystemExit(int(any(results)))


if __name__ == "__main__":
    main()
