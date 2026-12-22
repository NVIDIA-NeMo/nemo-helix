# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Prepare a private, content-addressed DeepSWE environment and its public task rows."""

import argparse
import hashlib
import json
import shutil
import ssl
import subprocess
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory

import yaml
from nhx_evals_sdk.agent_eval.runtimes.gym import discover_gym_tasks
from sandboxed_gym.environment_package import (
    environment_inventory as inventory,
)
from sandboxed_gym.environment_package import (
    inspect_environment_components,
    load_environment_package,
)
from sandboxed_gym.environment_package import (
    inventory_digest as digest,
)
from sandboxed_gym.runtime import codex_runtime

GYM_REVISION = "b4c8b03daf3f531ee0e43ab6bcbbd0306c013e25"
DATA_REVISION = "435ee89ec2f2e2289f33b0da4f992f0b7b7266b9"
BUILDER_VERSION = 2
GATEWAY_CA = "deepswe-gateway-ca.pem"
WHEEL_NAME = "annotated_types-0.8.0-py3-none-any.whl"
WHEEL_HASH = "f072f4d804ea359e4eaf198b1af7a8b0943881a87f31bb764f8bf219bb9419e0"
PILOT = (
    "anko-default-function-arguments",
    "mashumaro-flattened-dataclass-fields",
    "csstree-shorthand-expansion-compression",
)
SERVER = "resources_servers/deepswe"
AGENT = "responses_api_agents/deepswe_golden_agent"
RELAY = "environment_servers/deepswe_golden_relay"
SERVER_CONFIG = f"{SERVER}/configs/deepswe.yaml"
AGENT_CONFIG = f"{AGENT}/configs/deepswe_golden_agent.yaml"
ASSETS = (
    "task.toml",
    "instruction.md",
    "tests/test.sh",
    "tests/test.patch",
    "tests/grader.py",
    "tests/config.json",
    "solution/solution.patch",
)
SERVER_FILES = {
    "app.py": "b82e17d8c00d8b18ba626f8b1d413d74e25eca5134384ad844a8ac8b04b32650",
    "task_store.py": "d8282eeea11adf63a9c0b1da36a735ebd0b544a5d867a705badff73cf2295ddb",
    "task_schema.py": "20304a2d3a6808b7b43a35e67b40f02c758f2325d082b8bae6ca96d042532ead",
    "task_data.py": "ceb0ffc812d5bd5f4245ebfeba5dd37c2a20cc3b5dff9b8665689fa80c8b352e",
    "pyproject.toml": "c77096076094d734c92e3152e1f772b9483d1681117d166a157702d8068e53d6",
}
PREPARE_SHA256 = "1dc166ad83a773f3b740a749e9332957b93499a806200bce7fb5bc9aaa9e0d8e"


@dataclass(frozen=True)
class DeadlineBudget:
    collection_window_s: int = 9000
    agent_timeout_s: int = 5400
    verifier_timeout_s: int = 1800
    ready_s: int = 210
    staging_s: int = 500
    sandbox_create_timeout_s: int = 900
    host_bootstrap_s: int = 240

    def __post_init__(self):
        if self.collection_window_s < self.min_window_s:
            raise ValueError("Collection window cannot fit one complete episode")

    def check_manifest(self, agent, verifier):
        if (agent, verifier) != (self.agent_timeout_s, self.verifier_timeout_s):
            raise ValueError("Task deadlines have drifted")

    @property
    def max_exec_timeout_s(self):
        return max(self.agent_timeout_s + 60 + 30, self.verifier_timeout_s + 30 + 60)

    @property
    def episode_s(self):
        return self.agent_timeout_s + 90 + 300 + self.verifier_timeout_s + 90 + 2 * self.ready_s + self.staging_s

    @property
    def sandbox_ttl_s(self):
        return self.episode_s + 400

    @property
    def min_window_s(self):
        return 120 + self.episode_s + 120 + 120

    @property
    def host_ttl_s(self):
        return 1020 + self.host_bootstrap_s + self.collection_window_s + 180

    @property
    def step_ttl_s(self):
        return 300 + 120 + self.host_ttl_s

    @property
    def cleanup_bound_s(self):
        return max(self.host_ttl_s, self.sandbox_ttl_s) + self.sandbox_create_timeout_s


def file_hash(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def _validate_ids(ids):
    if not ids or len(set(ids)) != len(ids) or any(not i or Path(i).name != i or i == ".." for i in ids):
        raise ValueError("Invalid or duplicate DeepSWE IDs")


def discover(rows, ids):
    _validate_ids(ids)
    if tuple(r["task_id"] for r in rows) != tuple(ids):
        raise ValueError("Unexpected public task set or order")
    for row in rows:
        if set(row) != {"task_id", "verifier_metadata", "image", "responses_create_params", "subset", "split"} or row[
            "verifier_metadata"
        ] != {"task_id": row["task_id"]}:
            raise ValueError("Unexpected public task metadata")
        params = row["responses_create_params"]
        messages = params.get("input", [])
        if (
            set(params) != {"input"}
            or len(messages) != 1
            or set(messages[0]) != {"role", "content"}
            or messages[0]["role"] != "user"
            or not isinstance(messages[0]["content"], str)
        ):
            raise ValueError("Expected a single public instruction")
    tasks = discover_gym_tasks(
        (json.dumps(r).encode() for r in rows), name="deepswe", id_field="task_id", id_prefix="deepswe"
    )
    mapping = [
        dict(task_id=i, sdk_task_id=task.id, _ng_task_index=index, _ng_rollout_index=0)
        for index, (i, task) in enumerate(zip(ids, tasks, strict=True))
    ]
    return tasks, mapping


def _prepared(gym, source, budget):
    # Verify the precise preparation and server inputs before importing the upstream task parser.
    for name, expected in (SERVER_FILES | {"prepare.py": PREPARE_SHA256}).items():
        if file_hash(gym / SERVER / name) != expected:
            raise ValueError(f"Gym input mismatch: {name}")

    def git(*args):
        return subprocess.check_output(["git", "-C", str(source), *args], text=True).strip()

    if git("rev-parse", "HEAD") != DATA_REVISION or git("status", "--porcelain", "--", "tasks"):
        raise ValueError("Expected a clean, pinned DeepSWE checkout")
    from resources_servers.deepswe import prepare

    if Path(prepare.__file__).resolve() != (gym / SERVER / "prepare.py").resolve():
        raise ValueError("Set PYTHONPATH to the pinned Gym tree")
    store = prepare.DeepSWETaskStore(source / "tasks", expected_task_count=113)
    if len(store) != 113:
        raise ValueError("Expected 113 unique tasks")
    for task in store:
        budget.check_manifest(task.config.agent.timeout_sec, task.config.verifier.timeout_sec)
    with TemporaryDirectory() as temp:
        path = Path(temp) / "public.jsonl"
        prepare._write_jsonl(store, path)
        rows = [json.loads(line) for line in path.read_text().splitlines()]
    ids = tuple(row["task_id"] for row in rows)
    _validate_ids(ids)
    if len(ids) != 113 or set(ids) != set(store.task_ids):
        raise ValueError("Preparation changed the task set")
    return dict(zip(ids, rows, strict=True))


def _write_yaml(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(yaml.safe_dump(data))


LIVE_CONFIG = "responses_api_agents/codex_agent/configs/deepswe_codex.yaml"
# SHA-256 of the ordered binary digests in codex_runtime.FILES. Excludes gzip metadata.
RUNTIME_PIN = "86c1d00fbdc3f3743042f94ee3ec1153fb18c811dd04b43bb4da36fe2d8ba881"


def runtime_digest(root):
    checksum = hashlib.sha256()
    for name in codex_runtime.FILES:
        checksum.update(bytes.fromhex(file_hash(root / name)))
    return checksum.hexdigest()


def _live_environment(dest, runtime, resource, relay, concurrency, budget):
    if runtime_digest(runtime) != RUNTIME_PIN:
        raise ValueError("Expected pinned amd64 Node, Codex and ripgrep")
    archive = dest / codex_runtime.ARCHIVE
    archive.parent.mkdir()
    codex_runtime.pack(runtime, archive)
    model = {"type": "responses_api_models", "name": "policy_model"}
    resources = {"type": "resources_servers", "name": "deepswe_codex_resources_server"}
    resource.update(
        allowed_agents=["codex_agent"],
        is_verifying_golden_patch=False,
        # Only the broker can grant a verified destination. Gym would otherwise
        # synthesize provider_options.network_policy, which the broker rejects.
        enforce_agent_no_network=False,
        agent_runtime_path="${oc.env:DEEPSWE_CODEX_RUNTIME}",
        outcome_policy={"by_stage": {"verification": {"by_failure_kind": {"deepswe:test_deadline": "fail"}}}},
    )
    _write_yaml(
        dest / SERVER_CONFIG,
        {
            "sandbox": {"helix_broker": {}},
            "deepswe_codex_resources_server": {"resources_servers": {"deepswe": resource}},
        },
    )
    agent = dict(
        entrypoint="app.py",
        num_workers=1,
        resources_server=resources,
        model_server=model,
        codex_version="0.144.4",
        sandbox_runtime_dir="/tmp/nemo-gym-deepswe/runtime",
        concurrency=concurrency,
        timeout=budget.agent_timeout_s,
        session_close_timeout_seconds=60,
        verify_after_agent_error=False,
        model="gpt-6-luna",
        reasoning_effort="xhigh",
        model_server_forwards_reasoning_effort=True,
        model_context_window=262144,
        model_auto_compact_token_limit=196608,
        inherit_sandbox_environment=True,
        features={"multi_agent": False, "code_mode": False},
    )
    relay.update(
        resources_server=dict(resources), agent_server={"type": "responses_api_agents", "name": "deepswe_codex_agent"}
    )
    _write_yaml(
        dest / LIVE_CONFIG,
        {
            "deepswe_codex_agent": {"responses_api_agents": {"codex_agent": agent}},
            "deepswe_codex_environment_server": {"environment_servers": {"single_agent_turn_legacy": relay}},
        },
    )
    _write_yaml(
        dest / "nemo-environment.yaml",
        {
            "format": "wheels-v1",
            "metadata": {"name": "deepswe-v1-1-live"},
            "config_paths": [SERVER_CONFIG, LIVE_CONFIG],
        },
    )


def package_environment(dest, gym, source, ids, concurrency, budget, wheel, *, runtime=None):
    _validate_ids(ids)
    if not 1 <= concurrency <= len(ids):
        raise ValueError("Concurrency must fit the task set")
    dest.mkdir(mode=0o700)
    (dest / "wheels").mkdir()
    shutil.copyfile(wheel, dest / "wheels" / WHEEL_NAME)
    (dest / SERVER).mkdir(parents=True)
    for name in SERVER_FILES:
        shutil.copyfile(gym / SERVER / name, dest / SERVER / name)
    for task_id in ids:
        for name in ASSETS:
            relative = Path("tasks") / task_id / name
            (dest / relative).parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(source / relative, dest / relative)
    resource = {
        "entrypoint": "app.py",
        "domain": "coding",
        "verified": False,
        "tasks_dir": "${oc.env:NHX_ENVIRONMENT_PATH}/tasks",
        "expected_task_count": len(ids),
        "task_cpu_multiplier": 1.0,
        "task_memory_multiplier": 1.0,
        "allowed_agents": ["deepswe_golden_agent"],
        "is_verifying_golden_patch": True,
        "enforce_agent_no_network": True,
        "sandbox_provider": "sandbox",
        "sandbox_config": {"ttl_s": budget.sandbox_ttl_s, "ready_timeout_s": budget.ready_s},
        "logs_dir": "${oc.env:NHX_WORK_PATH}/deepswe",
        "include_model_patch_in_response": False,
        "clear_verifier_logs": True,
        "inconclusive_verification_retries": 0,
    }
    relay = {
        "entrypoint": "app.py",
        "num_workers": 1,
        "agent_server": {"type": "responses_api_agents", "name": "deepswe_golden_agent"},
        "default_episode_timeout_seconds": budget.episode_s,
        "cleanup_timeout_seconds": 60,
        "queue_timeout_seconds": 30,
        "max_concurrent_episodes": concurrency,
    }
    if runtime is not None:
        return _live_environment(dest, runtime, resource, relay, concurrency, budget)
    for directory, filename in ((AGENT, "golden_agent.py"), (RELAY, "golden_relay.py")):
        (dest / directory).mkdir(parents=True)
        shutil.copyfile(Path(__file__).with_name(filename), dest / directory / "app.py")
        (dest / directory / "requirements.txt").write_text("nemo-gym\n")
    _write_yaml(
        dest / SERVER_CONFIG,
        {"sandbox": {"helix_broker": {}}, "deepswe_resources_server": {"resources_servers": {"deepswe": resource}}},
    )
    agent = {
        "entrypoint": "app.py",
        "num_workers": 1,
        "resources_server": {"type": "resources_servers", "name": "deepswe_resources_server"},
    }
    _write_yaml(
        dest / AGENT_CONFIG,
        {
            "deepswe_golden_agent": {"responses_api_agents": {"deepswe_golden_agent": agent}},
            "deepswe_golden_environment_server": {"environment_servers": {"deepswe_golden_relay": relay}},
        },
    )
    _write_yaml(
        dest / "nemo-environment.yaml",
        {
            "format": "wheels-v1",
            "metadata": {"name": "deepswe-v1-1-golden"},
            "config_paths": [SERVER_CONFIG, AGENT_CONFIG],
        },
    )


def verify(root, approved, ids):
    _validate_ids(ids)
    package = load_environment_package(root)
    inspect_environment_components(package)
    if inventory(root) != approved:
        raise ValueError("FileSet does not match approved hashes")
    expected = {f"tasks/{i}/{name}" for i in ids for name in ASSETS}
    if expected != {name for name in approved if name.startswith("tasks/")}:
        raise ValueError("Private store does not match public rows")
    if not all(f"{SERVER}/{name}" in approved for name in SERVER_FILES):
        raise ValueError("Missing packaged server")


def stage_gateway_ca(root: Path, certificate: Path) -> None:
    """Package one public certificate. Never copy a key or extra PEM material into the FileSet."""
    text = certificate.read_text(encoding="ascii")
    der = ssl.PEM_cert_to_DER_cert(text)
    pem = ssl.DER_cert_to_PEM_cert(der)
    if text.strip() != pem.strip():
        raise ValueError("Expected a single PEM certificate")
    ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT).load_verify_locations(cadata=pem)
    (root / GATEWAY_CA).write_text(pem, encoding="ascii")


def build(
    gym, source, output, *, wheel, runtime=None, gateway_ca=None, full=False, concurrency=3, budget=DeadlineBudget()
):
    if gateway_ca is not None and runtime is None:
        raise ValueError("Gateway CA requires a live package")
    if file_hash(wheel) != WHEEL_HASH:
        raise ValueError("Expected the pinned annotated-types wheel from the host lock")
    rows = _prepared(gym, source, budget)
    ids = tuple(rows) if full else PILOT
    if not set(ids) <= rows.keys():
        raise ValueError("Unknown DeepSWE pilot IDs")
    selected = [rows[i] for i in ids]
    _, mapping = discover(selected, ids)
    output.mkdir(mode=0o700)
    root = output / "environment"
    package_environment(root, gym, source, ids, concurrency, budget, wheel, runtime=runtime)
    if gateway_ca is not None:
        stage_gateway_ca(root, gateway_ca)
    hashes = inventory(root)
    verify(root, hashes, ids)
    record = dict(
        builder=BUILDER_VERSION,
        gym=GYM_REVISION,
        data=DATA_REVISION,
        files=hashes,
        digest=digest(hashes),
        mapping=mapping,
        rows=selected,
        concurrency=concurrency,
    )
    (output / "approval.json").write_text(json.dumps(record, indent=2, sort_keys=True) + "\n")
    return record


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    for arg in ("gym", "source", "output"):
        parser.add_argument(arg, type=Path)
    parser.add_argument("--wheel", type=Path, required=True)
    parser.add_argument("--runtime", type=Path, help="Pinned runtime tree for a live FileSet")
    parser.add_argument("--gateway-ca", type=Path, help="Optional public PEM certificate for a private gateway")
    parser.add_argument("--full", action="store_true")
    parser.add_argument("--concurrency", type=int, default=3)
    print(build(**vars(parser.parse_args()))["digest"])
