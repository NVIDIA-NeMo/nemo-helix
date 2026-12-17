# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Compare embedded PDPs using the same data and decision workload."""

import argparse
import json
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from functools import partial
from math import ceil
from pathlib import Path
from threading import Barrier
from time import perf_counter_ns
from typing import Any, Literal

import yaml
from nhx.common.config import Configuration
from nhx.core.auth.app.embedded_pdp import evaluate, reload_policy, set_policy_data
from nhx.core.auth.config import AuthServiceConfig

Backend = Literal["wasmtime", "regorus"]
AUTHZ_DATA = Path(__file__).resolve().parents[2] / "services/core/auth/src/nhx/core/auth/assets/static-authz.yaml"


def run_case(call: Callable[[], dict[str, Any]], samples: int, workers: int) -> dict[str, float]:
    warm = Barrier(workers)
    started: list[int] = []
    finished: list[int] = []

    def sample() -> list[int]:
        for _ in range(10):
            call()
        warm.wait(timeout=30)
        started.append(perf_counter_ns())
        measurements = []
        for _ in range(samples):
            start = perf_counter_ns()
            call()
            measurements.append(perf_counter_ns() - start)
        finished.append(perf_counter_ns())
        return measurements

    with ThreadPoolExecutor(max_workers=workers) as pool:
        tasks = [pool.submit(sample) for _ in range(workers)]
        values = sorted(elapsed for task in tasks for elapsed in task.result())

    result = {f"p{p}_ms": round(values[ceil(len(values) * p / 100) - 1] / 1_000_000, 4) for p in (50, 95, 99)}
    result["requests_per_second"] = round(len(values) * 1_000_000_000 / (max(finished) - min(started)), 1)
    return result


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--samples", type=int, default=500, help="Timed decisions per worker and workload")
    parser.add_argument("--workers", type=int, default=1, help="Concurrent evaluator threads")
    parser.add_argument("--workspaces", type=int, default=100, help="Candidate workspaces in each batched decision")
    args = parser.parse_args()
    if min(args.samples, args.workers, args.workspaces) < 1:
        parser.error("samples, workers, and workspaces must be positive")

    data = yaml.safe_load(AUTHZ_DATA.read_text(encoding="utf-8"))
    candidates = ["bench", *(f"bench-{i}" for i in range(1, args.workspaces))]
    data["authz"]["principals"] = {"bench-user": {"workspaces": {"bench": ["Viewer"]}}}
    common = {"method": "GET", "path": "/apis/models/v2/workspaces/bench/models", "scopes": ["workspace:bench"]}
    workloads = {
        "allow": ("allow", {**common, "principal_id": "bench-user"}),
        "deny": ("allow", {**common, "principal_id": "missing-user"}),
        "batch": (
            "has_permissions",
            {"principal_id": "bench-user", "workspaces": candidates, "permissions": ["models.read"]},
        ),
    }
    backends: tuple[Backend, ...] = ("wasmtime", "regorus")
    decisions: dict[str, dict[str, Any]] = {}
    results = {}
    try:
        for backend in backends:
            Configuration.set_override(AuthServiceConfig(embedded_pdp_backend=backend))
            reload_policy()
            set_policy_data(data)
            by_workload = {}
            for name, (entrypoint, request) in workloads.items():
                decision = evaluate(entrypoint, request)
                if decisions.setdefault(name, decision) != decision:
                    raise RuntimeError(f"Policy decisions differ for {name}")
                if name in ("allow", "deny") and decision.get("allowed") != (name == "allow"):
                    raise RuntimeError(f"Unexpected decision for {name}: {decision}")
                if name == "batch" and decision.get("allowed_workspaces") != ["bench"]:
                    raise RuntimeError(f"Unexpected batch decision: {decision}")
                by_workload[name] = run_case(partial(evaluate, entrypoint, request), args.samples, args.workers)
            results[backend] = by_workload
    finally:
        Configuration.clear_override(AuthServiceConfig)
    print(json.dumps({"settings": vars(args), "results": results}, indent=2))


if __name__ == "__main__":
    main()
