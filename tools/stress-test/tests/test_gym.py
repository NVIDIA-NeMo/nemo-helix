# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

import io
import json
import tarfile
import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx
import pytest
from cluster import JobView
from config import ConfigError, Step, Sweep, format_catalog, load_sweep, override_run_key
from controller import execute_steps, selected_steps, step_summary
from gym_results import verify_agent_eval_archive
from gym_runner import clean_gym_jobs
from gym_workload import (
    MockModeError,
    build_gym_spec,
    ensure_igw_mock_model,
    gym_reward_metric_bundle,
    mock_model_name,
    resolve_internal_base_url,
    validate_gym_steps,
    verify_gateway_model,
)
from job_profile import ProfileCandidate, ProfileError, ProfileFacts, choose_profile, validate_profile
from main import app
from nemo_evals.jobs.agent_spec import AgentEvalInputSpec, AgentEvalTaskInput
from nemo_evals.shared.metric_bundles.bundles import bundle_metric
from nemo_evals.shared.metric_bundles.inline import InlineMetricBundlePackager
from nemo_helix_plugin.client.client import NemoClient
from nemo_helix_plugin.evals.types import SubmitAgentEvalJobRequest
from nhx_evals_sdk.agent_eval.runtimes.gym import GymRewardMetric
from pydantic import JsonValue
from records import (
    execution_inputs,
    gym_summary_path,
    gym_timeseries_path,
    gym_trials_path,
    marker_path,
    read_json,
    record_path,
    write_json,
)
from report import report_files, write_report
from submit_pool import submit_jobs_pool
from typer.testing import CliRunner

SWEEP_GYM = Path(__file__).resolve().parents[1] / "sweep-gym.yaml"


class _FakeClock:
    def __init__(self, start: float = 0.0) -> None:
        self.now = start
        self._lock = threading.Lock()

    def monotonic(self) -> float:
        with self._lock:
            return self.now

    def sleep(self, seconds: float) -> None:
        with self._lock:
            self.now += seconds


def _make_archive(trials: list[dict[str, object]], summary: dict[str, object] | None = None) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as archive:
        trials_bytes = ("\n".join(json.dumps(item) for item in trials) + "\n").encode("utf-8")
        info = tarfile.TarInfo(name="results/trials.jsonl")
        info.size = len(trials_bytes)
        archive.addfile(info, io.BytesIO(trials_bytes))
        if summary is not None:
            summary_bytes = json.dumps(summary).encode("utf-8")
            sinfo = tarfile.TarInfo(name="results/summary.json")
            sinfo.size = len(summary_bytes)
            archive.addfile(sinfo, io.BytesIO(summary_bytes))
    return buf.getvalue()


@dataclass
class _FakeGymCluster:
    clock: _FakeClock = field(default_factory=_FakeClock)
    jobs_state: dict[str, str] = field(default_factory=dict)
    job_phases: dict[str, list[str]] = field(default_factory=dict)
    specs: dict[str, dict[str, object]] = field(default_factory=dict)
    custom_fields: dict[str, dict[str, JsonValue]] = field(default_factory=dict)
    files: dict[str, bytes] = field(default_factory=dict)
    results: dict[str, bytes] = field(default_factory=dict)
    call_log: list[tuple[str, str]] = field(default_factory=list)
    prepare_calls: list[str] = field(default_factory=list)
    refuse_on_index: int | None = None
    ambiguous_on_index: int | None = None
    ambiguous_lands_on_server: bool = False
    default_reward: float = 1.0
    end_status: str = "completed"
    delete_stays_listed_polls: int = 0
    _lock: threading.Lock = field(default_factory=threading.Lock)
    _submit_count: int = 0

    def create_job(
        self,
        name: str,
        environment: dict[str, str],
        pod: object,
        profile_name: str,
        provider: str = "cpu",
        image: str | None = None,
    ) -> bool:
        del name, environment, pod, profile_name, provider, image
        return True

    def jobs(self, prefix: str) -> list[JobView]:
        del prefix
        return []

    def cancel(self, name: str) -> None:
        del name
        return

    def delete(self, name: str) -> None:
        del name
        return

    def read_result(self, name: str) -> bytes | None:
        del name
        return None

    def diagnose(self, name: str) -> dict[str, object]:
        del name
        return {}

    def write_file(self, path: str, data: bytes) -> None:
        with self._lock:
            self.files[path] = data

    def read_file(self, path: str) -> bytes | None:
        with self._lock:
            return self.files.get(path)

    def remove_prefix(self, prefix: str) -> None:
        with self._lock:
            for key in [k for k in self.files if k.startswith(prefix) and k != "run-owner.json"]:
                del self.files[key]

    def prepare_gym_model(self, step: Step, *, mock_prefix: str) -> tuple[str, str]:
        self.prepare_calls.append(f"{mock_prefix}{step.id}")
        return "stressr-gym", mock_model_name("gym", step)

    def create_gym_job(
        self,
        name: str,
        spec: dict[str, object],
        profile_name: str,
        custom_fields: dict[str, JsonValue],
    ) -> bool:
        del profile_name
        with self._lock:
            self._submit_count += 1
            idx = self._submit_count
            self.call_log.append(("create_gym_job", name))
            if self.refuse_on_index is not None and idx == self.refuse_on_index:
                return False
            if self.ambiguous_on_index is not None and idx == self.ambiguous_on_index:
                if self.ambiguous_lands_on_server:
                    self._register_job(name, spec, custom_fields)
                raise RuntimeError("simulated transport timeout")
            self._register_job(name, spec, custom_fields)
            return True

    def _register_job(self, name: str, spec: dict[str, object], custom_fields: dict[str, JsonValue]) -> None:
        self.specs[name] = spec
        self.custom_fields[name] = dict(custom_fields)
        self.jobs_state[name] = "queued"
        self.job_phases[name] = ["pending", "active", self.end_status]
        target = spec.get("target")
        tasks = spec.get("tasks")
        assert isinstance(target, dict)
        assert isinstance(tasks, list)
        repeats = int(target.get("num_repeats", 1))
        trials = [
            {
                "task_id": task.get("id"),
                "status": "completed",
                "metadata": {"reward": self.default_reward},
            }
            for task in tasks
            for _ in range(repeats)
        ]
        self.results[name] = _make_archive(trials, {"completed": len(trials)})

    def gym_jobs(self, prefix: str) -> list[JobView]:
        with self._lock:
            self.call_log.append(("gym_jobs", prefix))
            return [
                JobView(name=name, status=status)
                for name, status in sorted(self.jobs_state.items())
                if name.startswith(prefix)
            ]

    def cancel_gym_job(self, name: str) -> None:
        with self._lock:
            self.call_log.append(("cancel_gym_job", name))
            if name in self.jobs_state and self.jobs_state[name] not in {"completed", "error", "cancelled"}:
                self.jobs_state[name] = "cancelled"
                self.job_phases[name] = []

    def delete_gym_job(self, name: str) -> None:
        with self._lock:
            self.call_log.append(("delete_gym_job", name))
            if self.delete_stays_listed_polls > 0:
                self.delete_stays_listed_polls -= 1
                return
            self.jobs_state.pop(name, None)

    def read_gym_result(self, name: str) -> bytes | None:
        with self._lock:
            self.call_log.append(("read_gym_result", name))
            return self.results.get(name)

    def diagnose_gym_job(self, name: str) -> dict[str, object]:
        with self._lock:
            self.call_log.append(("diagnose_gym_job", name))
            return {"errors": [f"simulated error for {name}"], "log_tail": ["last line"]}

    def step_sleep(self, seconds: float) -> None:
        self.clock.sleep(seconds)
        with self._lock:
            for name, phases in list(self.job_phases.items()):
                if phases and name in self.jobs_state:
                    self.jobs_state[name] = phases.pop(0)
                elif self.delete_stays_listed_polls == 0 and name not in self.jobs_state:
                    continue


def test_sweep_gym_yaml_loads_and_validates_names() -> None:
    sweep = load_sweep(SWEEP_GYM)
    assert sweep.run_key == "gym"
    assert [step.id for step in sweep.steps] == ["gym-01", "gym-math-01", "gym-10", "gym-100", "gym-1000"]
    assert sweep.step("gym-01").environment == "mcqa"
    assert sweep.step("gym-math-01").environment == "math_with_judge"
    assert sweep.step("gym-1000").submit_concurrency == 32
    catalog = format_catalog("sweep-gym.yaml", sweep)
    assert "gym-01 gym count=1 env=mcqa" in catalog
    overridden = override_run_key(sweep, "gym2")
    assert overridden.mock_prefix == sweep.mock_prefix


def test_gym_config_rejects_gateway_without_model_name(tmp_path: Path) -> None:
    bad = tmp_path / "bad.yaml"
    bad.write_text(
        "run_key: gym\nsteps:\n  - {id: g1, kind: gym, count: 1, environment: mcqa, model_mode: gateway_model}\n"
    )
    with pytest.raises(ConfigError, match="model_name is required"):
        load_sweep(bad)


def test_internal_base_url_and_paid_scale_preflight() -> None:
    with pytest.raises(ConfigError, match="--internal-base-url"):
        resolve_internal_base_url("http://127.0.0.1:8080", None, "kubernetes_job")

    assert resolve_internal_base_url("http://127.0.0.1:8080/", None, "docker") == "http://host.docker.internal:8080"
    assert (
        resolve_internal_base_url("http://127.0.0.1:8080", "http://nemo-helix-api:8080/", "kubernetes_job")
        == "http://nemo-helix-api:8080"
    )
    assert resolve_internal_base_url("https://platform.test/", None, "kubernetes_job") == "https://platform.test"

    paid_step = Step(
        id="paid-20",
        kind="gym",
        count=11,
        duration_seconds=None,
        service=None,
        rate_per_second=None,
        environment="mcqa",
        environment_mode="colocated",
        model_mode="gateway_model",
        model_name="shared/llama3",
        tasks_per_job=2,
        num_repeats=1,
        eval_concurrency=2,
        startup_timeout_s=600,
        collection_timeout_s=120,
    )
    sweep = Sweep("gym", 1024, {}, (paid_step,))
    with pytest.raises(ConfigError, match="--allow-paid-scale"):
        validate_gym_steps(
            sweep,
            [paid_step],
            allow_paid_scale=False,
            base_url="https://platform.test",
            backend="kubernetes_job",
            internal_base_url=None,
        )
    assert (
        validate_gym_steps(
            sweep,
            [paid_step],
            allow_paid_scale=True,
            base_url="https://platform.test",
            backend="kubernetes_job",
            internal_base_url=None,
        )
        == "https://platform.test"
    )


def test_gym_profile_allows_custom_image_and_checks_cpu_and_ttl() -> None:
    candidates = [
        ProfileCandidate("default", "cpu", "kubernetes_job", "example/nhx-gym-tasks:latest", 600, 1200),
        ProfileCandidate("gpu", "gpu", "kubernetes_job", "example/nhx-gpu:latest", 600, 3600),
    ]
    facts = choose_profile(candidates, "default", require_stock_image=False)
    assert facts.provider == "cpu"
    step = load_sweep(SWEEP_GYM).step("gym-01")
    validate_profile(facts, [step], require_stock_image=False)

    too_long = Step(
        id="long",
        kind="gym",
        count=1,
        duration_seconds=None,
        service=None,
        rate_per_second=None,
        startup_timeout_s=1000,
        collection_timeout_s=400,
    )
    with pytest.raises(ProfileError, match="ttl_seconds_active"):
        validate_profile(facts, [too_long], require_stock_image=False)

    gpu_facts = ProfileFacts("gpu", "gpu", "kubernetes_job", None, 600, 3600)
    with pytest.raises(ProfileError, match="cpu execution profile"):
        validate_profile(gpu_facts, [step], require_stock_image=False)


def test_inline_gym_specs_and_metric_bundle_match_nemo_evals() -> None:
    expected_bundle = bundle_metric(GymRewardMetric(), InlineMetricBundlePackager()).model_dump(mode="json")
    assert gym_reward_metric_bundle() == expected_bundle

    sweep = load_sweep(SWEEP_GYM)
    for step_id in ("gym-01", "gym-math-01"):
        step = sweep.step(step_id)
        spec_dict = build_gym_spec(
            step,
            model_workspace="stressr-gym",
            model_name=mock_model_name("gym", step),
            internal_base_url="http://nemo-helix-api:8080",
        )
        validated = AgentEvalInputSpec.model_validate(spec_dict)
        assert isinstance(validated.tasks, list)
        task_inputs = [item for item in validated.tasks if isinstance(item, AgentEvalTaskInput)]
        assert len(task_inputs) == (step.tasks_per_job or 0)
        assert len({task.id for task in task_inputs}) == len(task_inputs)
        request = SubmitAgentEvalJobRequest(
            name=f"gym-{step_id}-1",
            profile="default",
            custom_fields={"stress_run_key": "gym"},
            spec=spec_dict,
        )
        dumped = request.model_dump(mode="json", exclude_none=True)
        assert dumped["name"] == f"gym-{step_id}-1"
        assert dumped["profile"] == "default"
        assert dumped["custom_fields"] == {"stress_run_key": "gym"}


def test_ensure_igw_mock_model_provisions_and_detects_disabled_mock() -> None:
    calls: list[tuple[str, str, dict[str, Any] | None]] = []
    chat_probes = 0
    post_provider_count = 0
    clock = _FakeClock()
    now = "2026-01-01T00:00:00Z"

    def _provider_payload(name: str = "igw-mock-mock-gym-mcqa") -> dict[str, object]:
        return {
            "id": "provider-1",
            "workspace": "stressr-gym",
            "name": name,
            "host_url": "http://mock.local",
            "created_at": now,
            "updated_at": now,
        }

    def _model_payload(name: str = "mock-gym-mcqa") -> dict[str, object]:
        return {
            "id": "model-1",
            "workspace": "stressr-gym",
            "name": name,
            "backend_format": "OPENAI_CHAT",
            "created_at": now,
            "updated_at": now,
        }

    def _vmodel_payload(name: str = "mock-gym-mcqa") -> dict[str, object]:
        return {
            "id": "vm-1",
            "workspace": "stressr-gym",
            "name": name,
            "default_model_entity": f"stressr-gym/{name}",
            "autoprovisioned": False,
            "created_at": now,
            "updated_at": now,
        }

    def _handler(request: httpx.Request) -> httpx.Response:
        nonlocal chat_probes, post_provider_count
        path = request.url.path
        body = json.loads(request.content.decode("utf-8")) if request.content else None
        calls.append((request.method, path, body))
        if path.endswith("/v1/chat/completions"):
            chat_probes += 1
            if chat_probes == 1:
                return httpx.Response(404, json={"detail": "not provisioned yet"})
            clock.sleep(1.5)
            return httpx.Response(
                200,
                json={"choices": [{"message": {"role": "assistant", "content": r"\boxed{B}"}}]},
            )
        if path.endswith("/v1/models"):
            return httpx.Response(200, json={"data": [{"id": "mock-gym-mcqa"}]})
        if path.endswith("/providers") and request.method == "POST":
            post_provider_count += 1
            if post_provider_count == 1:
                return httpx.Response(409, json={"detail": "exists"})
            return httpx.Response(200, json=_provider_payload())
        if "/providers/" in path and request.method == "DELETE":
            return httpx.Response(204)
        if "/providers/" in path and path.endswith("/status") and request.method in {"PUT", "PATCH"}:
            return httpx.Response(200, json=_provider_payload())
        if path.endswith("/models") and request.method == "POST":
            return httpx.Response(200, json=_model_payload())
        if path.endswith("/virtual-models") and request.method == "POST":
            return httpx.Response(200, json=_vmodel_payload())
        return httpx.Response(404, json={"detail": f"unhandled {request.method} {path}"})

    http_client = httpx.Client(transport=httpx.MockTransport(_handler))
    client = NemoClient(base_url="http://platform.test", http_client=http_client)
    try:
        ensure_igw_mock_model(
            client,
            workspace="stressr-gym",
            model_name="mock-gym-mcqa",
            mock_prefix="igw-mock-",
            environment="mcqa",
            clock=clock.monotonic,
            sleep=clock.sleep,
        )
    finally:
        client.close()

    methods = [(method, path) for method, path, _ in calls]
    assert ("DELETE", "/apis/models/v2/workspaces/stressr-gym/providers/igw-mock-mock-gym-mcqa") in methods
    assert any(path.endswith("/status") and method == "PUT" for method, path in methods)
    assert ("POST", "/apis/inference-gateway/v2/workspaces/stressr-gym/virtual-models") in methods

    # Verify 502 mock.local maps to actionable MockModeError
    def _mock_disabled(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path.endswith("/v1/chat/completions"):
            return httpx.Response(404, json={"detail": "missing"})
        if path.endswith("/v1/models"):
            return httpx.Response(502, json={"detail": "Cannot connect to host mock.local:80"})
        if path.endswith("/providers") and request.method == "POST":
            return httpx.Response(200, json=_provider_payload())
        if "/providers/" in path and path.endswith("/status") and request.method in {"PUT", "PATCH"}:
            return httpx.Response(200, json=_provider_payload())
        if path.endswith("/models") and request.method == "POST":
            return httpx.Response(200, json=_model_payload())
        if path.endswith("/virtual-models") and request.method == "POST":
            return httpx.Response(200, json=_vmodel_payload())
        return httpx.Response(404, json={"detail": f"unhandled {request.method} {path}"})

    disabled_client = NemoClient(
        base_url="http://platform.test", http_client=httpx.Client(transport=httpx.MockTransport(_mock_disabled))
    )
    try:
        with pytest.raises(MockModeError, match="NHX_INFERENCE_GATEWAY_MOCK_PROVIDER_PREFIX"):
            ensure_igw_mock_model(
                disabled_client,
                workspace="stressr-gym",
                model_name="mock-gym-mcqa",
                mock_prefix="igw-mock-",
                environment="mcqa",
                clock=clock.monotonic,
                sleep=clock.sleep,
            )
    finally:
        disabled_client.close()


def test_verify_gateway_model_creates_missing_virtual_model() -> None:
    clock = _FakeClock()
    created = False
    calls: list[tuple[str, str]] = []
    now = "2026-01-01T00:00:00Z"

    def _handler(request: httpx.Request) -> httpx.Response:
        nonlocal created
        path = request.url.path
        calls.append((request.method, path))
        if path.endswith("/v1/models"):
            return httpx.Response(200, json={"data": [{"id": "gateway-model"}]})
        if request.method == "GET" and path.endswith("/virtual-models/gateway-model"):
            if not created:
                return httpx.Response(404, json={"detail": "no virtual model"})
            return httpx.Response(
                200,
                json={
                    "id": "vm-1",
                    "workspace": "stressr-gym",
                    "name": "gateway-model",
                    "default_model_entity": "stressr-gym/gateway-model",
                    "autoprovisioned": False,
                    "created_at": now,
                    "updated_at": now,
                },
            )
        if request.method == "POST" and path.endswith("/virtual-models"):
            created = True
            return httpx.Response(
                200,
                json={
                    "id": "vm-1",
                    "workspace": "stressr-gym",
                    "name": "gateway-model",
                    "default_model_entity": "stressr-gym/gateway-model",
                    "autoprovisioned": False,
                    "created_at": now,
                    "updated_at": now,
                },
            )
        if request.method == "GET" and path.endswith("/models/gateway-model"):
            return httpx.Response(
                200,
                json={
                    "id": "model-1",
                    "workspace": "stressr-gym",
                    "name": "gateway-model",
                    "backend_format": "OPENAI_CHAT",
                    "created_at": now,
                    "updated_at": now,
                },
            )
        return httpx.Response(404, json={"detail": f"unhandled {request.method} {path}"})

    client = NemoClient(
        base_url="http://platform.test", http_client=httpx.Client(transport=httpx.MockTransport(_handler))
    )
    try:
        verify_gateway_model(
            client,
            workspace="stressr-gym",
            model_name="gateway-model",
            clock=clock.monotonic,
            sleep=clock.sleep,
        )
    finally:
        client.close()

    assert ("POST", "/apis/inference-gateway/v2/workspaces/stressr-gym/virtual-models") in calls


def test_submit_pool_bounds_concurrency_and_reconciles_ambiguous_posts(tmp_path: Path) -> None:
    clock = _FakeClock()
    in_flight = 0
    max_in_flight = 0
    lock = threading.Lock()
    barrier = threading.Barrier(4, timeout=2.0)

    def _concurrent_submit(name: str, _space: str) -> bool:
        nonlocal in_flight, max_in_flight
        with lock:
            in_flight += 1
            max_in_flight = max(max_in_flight, in_flight)
        try:
            if name in {"j1", "j2", "j3", "j4"}:
                barrier.wait()
            return True
        finally:
            with lock:
                in_flight -= 1

    assignments = [(f"j{i}", "ws") for i in range(1, 7)]
    res = submit_jobs_pool(assignments, _concurrent_submit, concurrency=4, clock=clock.monotonic)
    assert res.all_accepted is True
    assert max_in_flight == 4
    assert len(res.accepted) == 6

    # Ambiguous transport error on j2 where j2 actually landed on the server
    pre_submit_states: dict[str, str] = {}

    def _before(name: str, _space: str, _started: float, _wall: str) -> None:
        pre_submit_states[name] = "submitting"

    def _ambiguous_submit(name: str, _space: str) -> bool:
        assert pre_submit_states[name] == "submitting"
        if name == "j2":
            raise RuntimeError("socket closed after POST")
        return True

    outcome_res = submit_jobs_pool(
        [("j1", "ws"), ("j2", "ws"), ("j3", "ws")],
        _ambiguous_submit,
        concurrency=1,
        clock=clock.monotonic,
        on_before_submit=_before,
        reconcile_fn=lambda amb: {name for name, _ in amb if name == "j2"},
    )
    assert outcome_res.all_accepted is False
    assert [name for name, _ in outcome_res.accepted] == ["j1", "j2"]
    assert outcome_res.ambiguous == []
    assert outcome_res.outcomes["j2"].status == "accepted"


def test_verify_agent_eval_archive_distinguishes_mock_and_gateway_rewards() -> None:
    archive = _make_archive(
        [
            {"task_id": "t1", "status": "completed", "metadata": {"reward": 1.0}},
            {"task_id": "t2", "status": "completed", "metadata": {"reward": 0.0}},
        ]
    )
    mock_check = verify_agent_eval_archive(archive, expected_trials=2, require_perfect_reward=True)
    assert mock_check.passed is False
    assert "1.0" in (mock_check.reason or "")

    gateway_check = verify_agent_eval_archive(archive, expected_trials=2, require_perfect_reward=False)
    assert gateway_check.passed is True
    assert gateway_check.mean_reward == pytest.approx(0.5)

    missing_trials = verify_agent_eval_archive(_make_archive([]), expected_trials=2, require_perfect_reward=False)
    assert missing_trials.passed is False
    assert "expected 2 trial" in (missing_trials.reason or "")


def test_gym_step_verifies_before_delete_tracks_phases_and_renders_report(tmp_path: Path) -> None:
    step = load_sweep(SWEEP_GYM).step("gym-10")
    small = Step(
        id="gym-02",
        kind="gym",
        count=2,
        duration_seconds=None,
        service=None,
        rate_per_second=None,
        environment=step.environment,
        environment_mode=step.environment_mode,
        model_mode=step.model_mode,
        tasks_per_job=2,
        num_repeats=1,
        eval_concurrency=2,
        startup_timeout_s=600,
        collection_timeout_s=120,
        submit_concurrency=2,
        cleanup_concurrency=2,
        poll_seconds=1.0,
    )
    sweep = Sweep("gym", 1024, {}, (small,))
    cluster = _FakeGymCluster()
    run_dir = tmp_path / "runs"
    output_dir = tmp_path / "output"
    facts = ProfileFacts("default", "cpu", "kubernetes_job", None, 600, 3600)

    code = execute_steps(
        sweep,
        run_dir,
        selected_steps(sweep, run_dir, None, profile=facts),
        cluster,
        profile_name="default",
        provider="cpu",
        fileset="stressr-gym",
        ttl_before=600,
        ttl_active=3600,
        clock=cluster.clock.monotonic,
        sleep=cluster.step_sleep,
        poll_seconds=1.0,
        profile=facts,
        internal_base_url="http://nemo-helix-api:8080",
    )
    assert code == 0
    assert len(cluster.prepare_calls) == 1
    assert cluster.jobs_state == {}
    assert marker_path(run_dir, small.id).is_file()

    for idx in (1, 2):
        name = f"gym-gym-02-{idx}"
        read_pos = cluster.call_log.index(("read_gym_result", name))
        del_pos = cluster.call_log.index(("delete_gym_job", name))
        assert read_pos < del_pos
        record = read_json(record_path(run_dir, small.id, name))
        assert record["finalized"] is True
        assert record["passed"] is True
        assert record["queued_at"] == 0.0
        assert record["pending_at"] == 1.0
        assert record["active_at"] == 2.0
        assert record["terminal_seen_at"] == 3.0
        assert record["deleted_at"] == 3.0
        assert record["disappeared_at"] == 3.0
        assert gym_trials_path(run_dir, small.id, name).is_file()
        assert gym_summary_path(run_dir, small.id, name).is_file()
        assert f"steps/{small.id}/{name}.trials.jsonl" in cluster.files

    assert "2 submitted, 2 completed, 2 passed, 2 finalized; marker written" == step_summary(run_dir, small.id)

    # Resuming a completed Gym step is a no-op
    assert selected_steps(sweep, run_dir, None, profile=facts) == []

    write_report(sweep, run_dir, output_dir)
    markdown = (output_dir / "report.md").read_text()
    assert "## gym" in markdown
    assert "| Finalized | Passed |" in markdown
    assert "| 2 | completed=2 | 2 | 2 | 0 | 0 | 4/4 | 1.000 |" in markdown
    assert {path.name for path in report_files(output_dir)} == {"gym.svg", "report.html", "report.md"}


def test_gym_bad_reward_stops_sweep_after_cleanup_and_reports_failure(tmp_path: Path) -> None:
    s1 = Step(
        id="gym-01",
        kind="gym",
        count=1,
        duration_seconds=None,
        service=None,
        rate_per_second=None,
        environment="mcqa",
        environment_mode="colocated",
        model_mode="igw_mock",
        tasks_per_job=2,
        num_repeats=1,
        eval_concurrency=2,
        startup_timeout_s=600,
        collection_timeout_s=120,
        submit_concurrency=1,
        cleanup_concurrency=1,
        poll_seconds=1.0,
    )
    s2 = Step(
        id="gym-10",
        kind="gym",
        count=10,
        duration_seconds=None,
        service=None,
        rate_per_second=None,
        environment="mcqa",
        environment_mode="colocated",
        model_mode="igw_mock",
        tasks_per_job=2,
        num_repeats=1,
        eval_concurrency=2,
        startup_timeout_s=600,
        collection_timeout_s=120,
        submit_concurrency=4,
        cleanup_concurrency=4,
        poll_seconds=1.0,
    )
    sweep = Sweep("gym", 1024, {}, (s1, s2))
    cluster = _FakeGymCluster(default_reward=0.0)
    run_dir = tmp_path / "runs"
    output_dir = tmp_path / "output"
    facts = ProfileFacts("default", "cpu", "kubernetes_job", None, 600, 3600)

    code = execute_steps(
        sweep,
        run_dir,
        selected_steps(sweep, run_dir, None, profile=facts),
        cluster,
        profile_name="default",
        provider="cpu",
        fileset="stressr-gym",
        ttl_before=600,
        ttl_active=3600,
        clock=cluster.clock.monotonic,
        sleep=cluster.step_sleep,
        poll_seconds=1.0,
        profile=facts,
        internal_base_url="http://nemo-helix-api:8080",
    )
    assert code == 1
    assert cluster.jobs_state == {}
    assert not marker_path(run_dir, s1.id).is_file()
    assert not (run_dir / "steps" / s2.id).exists()
    rec = read_json(record_path(run_dir, s1.id, "gym-gym-01-1"))
    assert rec["finalized"] is True
    assert rec["passed"] is False
    assert "did not all equal 1.0" in str(rec["verification_error"])

    write_report(sweep, run_dir, output_dir)
    markdown = (output_dir / "report.md").read_text()
    assert "### gym-01 failures" in markdown
    assert "did not all equal 1.0" in markdown


def test_gym_refusal_and_leftover_recovery_and_clean_jobs(tmp_path: Path) -> None:
    step = load_sweep(SWEEP_GYM).step("gym-10")
    s3 = Step(
        id="gym-03",
        kind="gym",
        count=3,
        duration_seconds=None,
        service=None,
        rate_per_second=None,
        environment=step.environment,
        environment_mode=step.environment_mode,
        model_mode=step.model_mode,
        tasks_per_job=1,
        num_repeats=1,
        eval_concurrency=1,
        startup_timeout_s=600,
        collection_timeout_s=120,
        submit_concurrency=1,
        cleanup_concurrency=2,
        poll_seconds=1.0,
    )
    sweep = Sweep("gym", 1024, {}, (s3,))
    cluster = _FakeGymCluster(refuse_on_index=2)
    run_dir = tmp_path / "runs"
    facts = ProfileFacts("default", "cpu", "kubernetes_job", None, 600, 3600)

    # Pre-existing leftover from interrupted run gets finalized & deleted before new submit
    cluster.jobs_state["gym-gym-03-9"] = "active"
    cluster.job_phases["gym-gym-03-9"] = ["completed"]
    cluster.results["gym-gym-03-9"] = _make_archive([{"status": "completed", "metadata": {"reward": 1.0}}])

    code = execute_steps(
        sweep,
        run_dir,
        selected_steps(sweep, run_dir, None, profile=facts),
        cluster,
        profile_name="default",
        provider="cpu",
        fileset="stressr-gym",
        ttl_before=600,
        ttl_active=3600,
        clock=cluster.clock.monotonic,
        sleep=cluster.step_sleep,
        poll_seconds=1.0,
        profile=facts,
        internal_base_url="http://nemo-helix-api:8080",
    )
    assert code == 1
    assert "gym-gym-03-9" not in cluster.jobs_state
    assert "gym-gym-03-1" not in cluster.jobs_state
    assert read_json(record_path(run_dir, s3.id, "gym-gym-03-2"))["submit"] == "refused"

    # clean_gym_jobs cancels active and deletes terminal jobs
    cluster.jobs_state["gym-gym-03-1"] = "active"
    cluster.jobs_state["gym-gym-03-2"] = "completed"
    assert (
        clean_gym_jobs(
            cluster,
            "gym-",
            concurrency=2,
            clock=cluster.clock.monotonic,
            sleep=cluster.step_sleep,
            budget=20,
            poll_seconds=1.0,
        )
        is True
    )
    assert cluster.jobs_state == {}


def test_cli_gym_rejects_image_and_missing_internal_base_url(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    runner = CliRunner()
    res = runner.invoke(
        app,
        ["run", "--context", "local", "--config", str(SWEEP_GYM), "--step", "gym-01", "--image", "custom:latest"],
    )
    assert res.exit_code == 1
    assert "--image is not supported" in res.output

    class _DummyCluster:
        def verify_run_fileset(self, *, claim: bool) -> bool:
            del claim
            return True

    facts = ProfileFacts("default", "cpu", "kubernetes_job", None, 600, 3600)
    monkeypatch.setattr("main._dirs", lambda _key: (tmp_path / "r", tmp_path / "o"))
    monkeypatch.setattr("main._open_workspace", lambda *_args: (_DummyCluster(), facts, "http://127.0.0.1:8080", False))
    res2 = runner.invoke(
        app,
        ["run", "--context", "local", "--config", str(SWEEP_GYM), "--step", "gym-01"],
    )
    assert res2.exit_code == 1
    assert "--internal-base-url" in res2.output


def test_gym_ambiguous_post_reconciles_and_cleans_up_landed_job(tmp_path: Path) -> None:
    s1 = Step(
        id="gym-02",
        kind="gym",
        count=2,
        duration_seconds=None,
        service=None,
        rate_per_second=None,
        environment="mcqa",
        environment_mode="colocated",
        model_mode="igw_mock",
        tasks_per_job=1,
        num_repeats=1,
        eval_concurrency=1,
        startup_timeout_s=600,
        collection_timeout_s=120,
        submit_concurrency=1,
        cleanup_concurrency=2,
        poll_seconds=1.0,
    )
    sweep = Sweep("gym", 1024, {}, (s1,))
    cluster = _FakeGymCluster(ambiguous_on_index=2, ambiguous_lands_on_server=True)
    run_dir = tmp_path / "runs"
    facts = ProfileFacts("default", "cpu", "kubernetes_job", None, 600, 3600)

    code = execute_steps(
        sweep,
        run_dir,
        selected_steps(sweep, run_dir, None, profile=facts),
        cluster,
        profile_name="default",
        provider="cpu",
        fileset="stressr-gym",
        ttl_before=600,
        ttl_active=3600,
        clock=cluster.clock.monotonic,
        sleep=cluster.step_sleep,
        poll_seconds=1.0,
        profile=facts,
        internal_base_url="http://nemo-helix-api:8080",
    )
    assert code == 1
    assert cluster.jobs_state == {}
    assert read_json(record_path(run_dir, s1.id, "gym-gym-02-2"))["submit"] == "accepted"
    assert read_json(record_path(run_dir, s1.id, "gym-gym-02-2"))["finalized"] is True


def test_gym_records_status_timeseries_during_submit_and_wait(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    step = Step(
        id="gym-ts",
        kind="gym",
        count=3,
        duration_seconds=None,
        service=None,
        rate_per_second=None,
        environment="mcqa",
        environment_mode="colocated",
        model_mode="igw_mock",
        tasks_per_job=1,
        num_repeats=1,
        eval_concurrency=1,
        startup_timeout_s=600,
        collection_timeout_s=120,
        submit_concurrency=1,
        cleanup_concurrency=2,
        poll_seconds=1.0,
    )
    sweep = Sweep("gym", 1024, {}, (step,))
    cluster = _FakeGymCluster()
    original_create = cluster.create_gym_job

    def _slow_create(
        name: str,
        spec: dict[str, object],
        profile_name: str,
        custom_fields: dict[str, JsonValue],
    ) -> bool:
        cluster.clock.sleep(1.0)
        return original_create(name, spec, profile_name, custom_fields)

    monkeypatch.setattr(cluster, "create_gym_job", _slow_create)
    run_dir = tmp_path / "runs"
    output_dir = tmp_path / "output"
    facts = ProfileFacts("default", "cpu", "kubernetes_job", None, 600, 3600)

    code = execute_steps(
        sweep,
        run_dir,
        selected_steps(sweep, run_dir, None, profile=facts),
        cluster,
        profile_name="default",
        provider="cpu",
        fileset="stressr-gym",
        ttl_before=600,
        ttl_active=3600,
        clock=cluster.clock.monotonic,
        sleep=cluster.step_sleep,
        poll_seconds=1.0,
        profile=facts,
        internal_base_url="http://nemo-helix-api:8080",
    )
    assert code == 0
    ts_lines = [
        json.loads(line)
        for line in gym_timeseries_path(run_dir, step.id).read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    phases = [entry["phase"] for entry in ts_lines]
    assert "submit" in phases
    assert "wait" in phases
    assert all("scan_duration_s" in entry and entry["scan_duration_s"] >= 0.0 for entry in ts_lines)
    write_report(sweep, run_dir, output_dir)
    markdown = (output_dir / "report.md").read_text()
    assert f"{step.id}` ran on profile" in markdown
    assert "timeseries: samples=" in markdown
    assert "scan p50/p95/max=" in markdown


def test_gym_aborts_early_when_error_rate_exceeds_threshold(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    step = Step(
        id="gym-abort",
        kind="gym",
        count=20,
        duration_seconds=None,
        service=None,
        rate_per_second=None,
        environment="mcqa",
        environment_mode="colocated",
        model_mode="igw_mock",
        tasks_per_job=1,
        num_repeats=1,
        eval_concurrency=1,
        startup_timeout_s=600,
        collection_timeout_s=120,
        submit_concurrency=4,
        cleanup_concurrency=4,
        poll_seconds=1.0,
    )
    sweep = Sweep("gym", 1024, {}, (step,))
    cluster = _FakeGymCluster()
    original_register = cluster._register_job
    register_count = 0

    def _register_with_early_errors(name: str, spec: dict[str, object], custom_fields: dict[str, JsonValue]) -> None:
        nonlocal register_count
        original_register(name, spec, custom_fields)
        register_count += 1
        if register_count <= 2:
            cluster.job_phases[name] = ["error"]
        else:
            cluster.job_phases[name] = ["active"] * 50 + ["completed"]

    monkeypatch.setattr(cluster, "_register_job", _register_with_early_errors)
    run_dir = tmp_path / "runs"
    facts = ProfileFacts("default", "cpu", "kubernetes_job", None, 600, 3600)

    code = execute_steps(
        sweep,
        run_dir,
        selected_steps(sweep, run_dir, None, profile=facts),
        cluster,
        profile_name="default",
        provider="cpu",
        fileset="stressr-gym",
        ttl_before=600,
        ttl_active=3600,
        clock=cluster.clock.monotonic,
        sleep=cluster.step_sleep,
        poll_seconds=1.0,
        profile=facts,
        internal_base_url="http://nemo-helix-api:8080",
    )
    assert code == 1
    assert cluster.jobs_state == {}
    assert not marker_path(run_dir, step.id).is_file()
    assert cluster.clock.monotonic() < 10.0
    assert any(call[0] == "cancel_gym_job" for call in cluster.call_log)


def _gym_step(step_id: str, count: int, *, submit_concurrency: int = 4) -> Step:
    return Step(
        id=step_id,
        kind="gym",
        count=count,
        duration_seconds=None,
        service=None,
        rate_per_second=None,
        environment="mcqa",
        environment_mode="colocated",
        model_mode="igw_mock",
        tasks_per_job=1,
        num_repeats=1,
        eval_concurrency=1,
        startup_timeout_s=600,
        collection_timeout_s=120,
        submit_concurrency=submit_concurrency,
        cleanup_concurrency=4,
        poll_seconds=1.0,
    )


def _execute_gym(sweep: Sweep, run_dir: Path, cluster: _FakeGymCluster, *, ttl_before: int, ttl_active: int) -> int:
    facts = ProfileFacts("default", "cpu", "kubernetes_job", None, ttl_before, ttl_active)
    return execute_steps(
        sweep,
        run_dir,
        selected_steps(sweep, run_dir, None, profile=facts),
        cluster,
        profile_name="default",
        provider="cpu",
        fileset="stressr-gym",
        ttl_before=ttl_before,
        ttl_active=ttl_active,
        clock=cluster.clock.monotonic,
        sleep=cluster.step_sleep,
        poll_seconds=1.0,
        profile=facts,
        internal_base_url="http://nemo-helix-api:8080",
    )


def _created_names(cluster: _FakeGymCluster) -> list[str]:
    return [name for kind, name in cluster.call_log if kind == "create_gym_job"]


def test_gym_timeout_cancels_every_running_job(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    step = _gym_step("gym-stuck", 5, submit_concurrency=5)
    sweep = Sweep("gym", 1024, {}, (step,))
    cluster = _FakeGymCluster()
    original_register = cluster._register_job

    def _register_stuck(name: str, spec: dict[str, object], custom_fields: dict[str, JsonValue]) -> None:
        original_register(name, spec, custom_fields)
        cluster.job_phases[name] = ["active"] * 1000

    monkeypatch.setattr(cluster, "_register_job", _register_stuck)

    code = _execute_gym(sweep, tmp_path / "runs", cluster, ttl_before=5, ttl_active=5)

    assert code == 1
    cancelled = {name for kind, name in cluster.call_log if kind == "cancel_gym_job"}
    assert cancelled == set(_created_names(cluster))
    assert set(cluster.jobs_state.values()) == {"cancelled"}


def test_gym_submit_phase_aborts_when_error_rate_exceeds_threshold(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    step = _gym_step("gym-submit-abort", 40, submit_concurrency=1)
    sweep = Sweep("gym", 1024, {}, (step,))
    cluster = _FakeGymCluster()
    original_register = cluster._register_job
    original_create = cluster.create_gym_job

    def _register_errored(name: str, spec: dict[str, object], custom_fields: dict[str, JsonValue]) -> None:
        original_register(name, spec, custom_fields)
        cluster.job_phases[name] = ["error"]

    def _create_while_time_passes(
        name: str,
        spec: dict[str, object],
        profile_name: str,
        custom_fields: dict[str, JsonValue],
    ) -> bool:
        cluster.step_sleep(1.0)
        return original_create(name, spec, profile_name, custom_fields)

    monkeypatch.setattr(cluster, "_register_job", _register_errored)
    monkeypatch.setattr(cluster, "create_gym_job", _create_while_time_passes)

    code = _execute_gym(sweep, tmp_path / "runs", cluster, ttl_before=600, ttl_active=3600)

    assert code == 1
    assert len(_created_names(cluster)) < step.count
    assert cluster.jobs_state == {}


def test_restart_after_delete_without_finalized_does_not_replay_workload(tmp_path: Path) -> None:
    step = _gym_step("gym-restart", 3)
    sweep = Sweep("gym", 1024, {}, (step,))
    cluster = _FakeGymCluster()
    run_dir = tmp_path / "runs"
    assert _execute_gym(sweep, run_dir, cluster, ttl_before=600, ttl_active=3600) == 0
    assert cluster.jobs_state == {}

    # Crash after deletion was recorded but before the disappearance check wrote `finalized`.
    for name in cluster.specs:
        path = record_path(run_dir, step.id, name)
        record = read_json(path)
        assert record.get("deleted_at") is not None
        record.pop("finalized")
        write_json(path, record)
    marker_path(run_dir, step.id).unlink()

    created_before = len(_created_names(cluster))
    assert _execute_gym(sweep, run_dir, cluster, ttl_before=600, ttl_active=3600) == 0
    assert len(_created_names(cluster)) == created_before


def test_gym_config_rejects_sandboxed_environment_mode(tmp_path: Path) -> None:
    bad = tmp_path / "bad.yaml"
    bad.write_text(
        "run_key: gym\nsteps:\n"
        "  - {id: g1, kind: gym, count: 1, environment: mcqa, environment_mode: sandboxed, model_mode: igw_mock}\n"
    )
    with pytest.raises(ConfigError, match="not wired into this harness"):
        load_sweep(bad)


def test_gym_inputs_do_not_depend_on_the_image_flag() -> None:
    step = _gym_step("gym-image", 1)
    sweep = Sweep("gym", 1024, {}, (step,))
    assert execution_inputs(sweep, step, "custom:latest", "", None)["image"] == ""


def test_cli_run_reports_config_error_without_traceback(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    class _DummyCluster:
        def verify_run_fileset(self, *, claim: bool) -> bool:
            del claim
            return True

    def _raise_config_error(*_args: object, **_kwargs: object) -> None:
        raise ConfigError("gateway model is missing for gym-01")

    facts = ProfileFacts("default", "cpu", "kubernetes_job", None, 600, 3600)
    monkeypatch.setattr("main._dirs", lambda _key: (tmp_path / "r", tmp_path / "o"))
    monkeypatch.setattr("main._open_workspace", lambda *_args: (_DummyCluster(), facts, "http://127.0.0.1:8080", False))
    monkeypatch.setattr("main.execute_steps", _raise_config_error)
    res = CliRunner().invoke(
        app,
        [
            "run",
            "--context",
            "local",
            "--config",
            str(SWEEP_GYM),
            "--step",
            "gym-01",
            "--internal-base-url",
            "http://nemo-helix-api:8080",
        ],
    )
    assert res.exit_code == 1
    assert "gateway model is missing for gym-01" in res.output
    assert "Traceback" not in res.output


def test_gym_chart_row_preserves_none_throughput(tmp_path: Path) -> None:
    from gym_report import gym_chart_row

    step = _gym_step("gym-no-tp", 1)
    assert gym_chart_row(tmp_path, step) == ("gym-no-tp", None)


def test_gym_queue_wait_excludes_unobserved_active_and_handles_early_active(tmp_path: Path) -> None:
    from gym_results import aggregate_gym_metrics

    step = _gym_step("gym-timing", 2)
    # Job 1: finishes between polls (no active_at) -> queue wait must not be inflated by execution time.
    write_json(
        record_path(tmp_path, step.id, "gym-gym-timing-1"),
        {
            "job_name": "gym-gym-timing-1",
            "submit": "accepted",
            "status_history": ["completed"],
            "finalized": True,
            "result_registered": True,
            "passed": True,
            "clock_id": "c1",
            "terminal_clock_id": "c1",
            "submit_started_at": 10.0,
            "submitted_at": 11.0,
            "terminal_seen_at": 51.0,
        },
    )
    # Job 2: active_at observed before submitted_at returned -> queue_wait=0.0, active=term-active_at.
    write_json(
        record_path(tmp_path, step.id, "gym-gym-timing-2"),
        {
            "job_name": "gym-gym-timing-2",
            "submit": "accepted",
            "status_history": ["active", "completed"],
            "finalized": True,
            "result_registered": True,
            "passed": True,
            "clock_id": "c1",
            "terminal_clock_id": "c1",
            "submit_started_at": 10.0,
            "submitted_at": 15.0,
            "active_at": 12.0,
            "terminal_seen_at": 42.0,
        },
    )
    stats = aggregate_gym_metrics(tmp_path, step)
    assert stats.queue_p50 == pytest.approx(0.0)
    assert stats.active_p50 == pytest.approx(30.0)


def test_submit_pool_treats_poll_exception_as_abort() -> None:
    now = [0.0]

    def clock() -> float:
        now[0] += 1.0
        return now[0]

    def failing_poll() -> bool:
        raise RuntimeError("transient 503")

    result = submit_jobs_pool(
        [("j1", "ws"), ("j2", "ws"), ("j3", "ws")],
        lambda _name, _ws: True,
        concurrency=1,
        clock=clock,
        on_poll=failing_poll,
        poll_interval_s=0.5,
    )
    assert result.all_accepted is False
    assert result.accepted == [("j1", "ws")]


def test_clean_gym_jobs_deletes_terminal_subset_while_active_remains() -> None:
    from gym_runner import clean_gym_jobs

    class _StuckActiveCluster(_FakeGymCluster):
        def cancel_gym_job(self, name: str) -> None:
            del name

    cluster = _StuckActiveCluster()
    cluster.jobs_state = {"gym-1": "completed", "gym-2": "active"}
    now = [0.0]

    def clock() -> float:
        return now[0]

    def sleep(dt: float) -> None:
        now[0] += dt

    ok = clean_gym_jobs(cluster, "gym-", concurrency=2, clock=clock, sleep=sleep, budget=1.0, poll_seconds=1.0)
    assert ok is False
    assert "gym-1" not in cluster.jobs_state
    assert "gym-2" in cluster.jobs_state


def test_gym_result_collection_error_is_isolated_per_job(tmp_path: Path) -> None:
    class _OneFailingDownloadCluster(_FakeGymCluster):
        def read_gym_result(self, name: str) -> bytes | None:
            if name.endswith("-2"):
                raise RuntimeError("503 on download")
            return super().read_gym_result(name)

    step = _gym_step("gym-iso", 2)
    sweep = Sweep("gym", 1024, {}, (step,))
    cluster = _OneFailingDownloadCluster()
    run_dir = tmp_path / "runs"
    assert _execute_gym(sweep, run_dir, cluster, ttl_before=600, ttl_active=3600) == 1
    assert "gym-gym-iso-1" not in cluster.jobs_state
    assert "gym-gym-iso-2" in cluster.jobs_state
    assert read_json(record_path(run_dir, step.id, "gym-gym-iso-1"))["finalized"] is True


def test_report_pod_parameters_align_mixed_gym_measurements(tmp_path: Path) -> None:
    from config import PodSize
    from report import _pod_parameters

    step_a = _gym_step("gym-01", 1)
    step_b = _gym_step("gym-10", 10)
    pod = PodSize("2", "4Gi", "4", "16Gi")
    sweep = Sweep("gym", 1024, {"gym": pod}, (step_a, step_b))
    write_json(tmp_path / "steps" / step_a.id / "measurement.json", {**step_a.measurement(), **pod.measurement()})
    write_json(tmp_path / "steps" / step_b.id / "measurement.json", step_b.measurement())
    rows_a = _pod_parameters(sweep, tmp_path, step_a, recorded=True)
    rows_b = _pod_parameters(sweep, tmp_path, step_b, recorded=True)
    assert len(rows_a) == len(rows_b) == 4
    assert all(val == "unrecorded" for _label, val in rows_b)
