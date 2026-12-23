# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Measure warm Rego decisions, not HTTP, with one backend per process. See README.md."""

import argparse
import hashlib
import json
import math
import os
import platform
import sys
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from importlib.metadata import version
from pathlib import Path
from threading import Barrier
from time import perf_counter_ns
from typing import Any

import yaml
from nhx.core.auth.app.scope_families import with_scope_families

AUTH = Path(__file__).resolve().parents[3] / "services/core/auth/src/nhx/core/auth"
Document = dict[str, Any]
Case = tuple[str, Document, Document]
Evaluate = Callable[[str, Document], Document]


def fingerprint(value: object) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def fixtures(workspaces: int) -> tuple[Document, dict[str, list[Case]]]:
    # The first three workloads match the shape used in the Regorus comparison (#5049).
    data = yaml.safe_load((AUTH / "assets/static-authz.yaml").read_text())
    names = ["bench", *(f"bench-{i}" for i in range(1, workspaces))]
    data["authz"]["principals"] = {"bench-user": {"workspaces": {"bench": ["Viewer"]}}}
    route = {"method": "GET", "path": "/apis/models/v2/workspaces/bench/models", "scopes": ["workspace:bench"]}
    cases: dict[str, list[Case]] = {}
    for name, identity, allowed in [("allow", "bench-user", True), ("deny", "missing-user", False)]:
        cases[name] = [
            (
                "allow",
                {**route, "principal_id": identity},
                {"allowed": allowed, "headers": {"X-NHX-Authorized": str(allowed).lower()}},
            )
        ]
    cases["batch"] = [
        (
            "has_permissions",
            {"principal_id": "bench-user", "workspaces": names, "permissions": ["models.read"]},
            {"allowed_workspaces": ["bench"]},
        )
    ]
    return data, cases


def bulk_fixtures() -> tuple[Document, dict[str, list[Case]]]:
    data, _ = fixtures(1)
    names = [f"bench-{i:05d}" for i in range(1000)]
    principals = {
        f"user-{i}": {"workspaces": {names[(i + j) % 1000]: ["Viewer"] for j in range(10)}} for i in range(1000)
    }
    principals["distinct"] = {"workspaces": {name: [f"Distinct{i}"] for i, name in enumerate(names)}}
    for i in range(1000):
        data["authz"]["roles"][f"Distinct{i}"] = {
            "permissions": [f"bench.p{i}"] + (["models.read"] if i % 2 == 0 else [])
        }
    principals["admin"] = {"workspaces": {"system": ["HelixAdmin"]}}
    principals["service:bench"] = {"workspaces": {names[0]: ["Editor"]}}
    data["authz"]["principals"] = principals
    cases: dict[str, list[Case]] = {}

    def route(path: str, identity: str, allowed: bool) -> Case:
        return (
            "allow",
            {"method": "GET", "path": path, "principal_id": identity},
            {"allowed": allowed, "headers": {"X-NHX-Authorized": str(allowed).lower()}},
        )

    path = f"/apis/models/v2/workspaces/{names[0]}/models"
    cases["mixed"] = [
        route("/health/live", "", True),
        route(path, "service:bench", True),
        route(path, "admin", True),
        *([route(path, "user-0", True)] * 4),
        *([route(path, "unbound", False)] * 2),
        (
            "has_permissions",
            {"principal_id": "user-0", "workspace": names[0], "permissions": ["models.read"]},
            {"allowed": True},
        ),
        ("has_role", {"principal_id": "user-0", "workspace": names[0], "role": "Viewer"}, {"has_role": True}),
    ]
    cases["delegated"] = [
        (
            "has_permissions",
            {
                "principal_id": "service:bench",
                "on_behalf_of_principal_id": "user-0",
                "workspace": names[0],
                "actor_permissions": [actor],
                "subject_permissions": [subject],
            },
            {"allowed": ok},
        )
        for actor, subject, ok in [
            ("models.read", "models.read", True),
            ("unknown.permission", "models.read", False),
            ("models.read", "unknown.permission", False),
        ]
    ]
    wildcard = "/apis/models/v2/workspaces/-/models"
    cases["wildcardGET"] = [route(wildcard, "admin", True), route(wildcard, "unbound", False)]
    for n in (64, 1000):
        for name, identity, expected in [("shared", "user-0", names[:10]), ("distinct", "distinct", names[:n:2])]:
            cases[f"{name}{n}"] = [
                (
                    "has_permissions",
                    {"principal_id": identity, "workspaces": names[:n], "permissions": ["models.read"]},
                    {"allowed_workspaces": expected},
                )
            ]
    aliases = [f"unknown-{i}" for i in range(15)]
    cases["aliases16"] = [
        (
            "has_permissions",
            {
                "principal_id": "unbound",
                "actor_aliases": [*aliases, last],
                "workspace": names[0],
                "permissions": ["models.read"],
            },
            {"allowed": ok},
        )
        for last, ok in [("user-0", True), ("unknown", False)]
    ]
    return data, cases


def prepare(backend: str, data: Document) -> tuple[Evaluate, Callable[[], None]]:
    if backend == "wasmtime":
        from nhx.core.auth.app.embedded_pdp.engine import evaluate, set_policy_data

        set_policy_data(data)
        return evaluate, lambda: None

    from opa_bindings import OpaEngine  # ty: ignore[unresolved-import] -- benchmark-only extra

    # add_data merges. Use a fresh, fully populated engine per fixture; do not
    # mutate the graph during a timed run or share it between publications.
    engine = OpaEngine()
    try:
        for path in sorted((AUTH / "app/policies").glob("*.rego")):
            engine.add_policy(path.name, path.read_text())
        engine.add_data(with_scope_families(data))
        for entry in ("allow", "has_permissions", "has_role"):
            engine.eval_document(f"authz.{entry}", {})
    except BaseException:
        engine.close()
        raise
    return lambda entry, req: engine.eval_document(f"authz.{entry}", req), engine.close


def measure(evaluate: Evaluate, cases: list[Case], samples: int, workers: int) -> Document:
    barrier = Barrier(workers)

    def worker() -> tuple[int, int, list[int]]:
        def call(index: int) -> int:
            entry, req, expected = cases[index % len(cases)]
            t = perf_counter_ns()
            decision = evaluate(entry, req)
            elapsed = perf_counter_ns() - t
            if decision != expected:
                raise ValueError(f"{entry}: expected {expected!r}, got {decision!r}")
            return elapsed

        try:
            for i in range(10):
                call(i)
            barrier.wait(timeout=60)
        except BaseException:
            barrier.abort()
            raise
        t = perf_counter_ns()
        values = [call(i) for i in range(samples)]
        return t, perf_counter_ns(), values

    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures = [pool.submit(worker) for _ in range(workers)]
        runs = [f.result() for f in futures]
    elapsed = max(end for _, end, _ in runs) - min(start for start, _, _ in runs)
    timings = sorted(t for _, _, values in runs for t in values)
    return {
        "count": len(timings),
        "p50_ms": timings[math.ceil(len(timings) * 0.50) - 1] / 1e6,
        "p95_ms": timings[math.ceil(len(timings) * 0.95) - 1] / 1e6,
        "mean_ms": sum(timings) / len(timings) / 1e6,
        "wall_s": elapsed / 1e9,
        "rps": len(timings) * 1e9 / elapsed,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("backend", choices=["wasmtime", "go"])
    parser.add_argument("--workers", type=int, default=1)
    parser.add_argument("--samples", type=int, default=100, help="timed calls per worker per workload")
    parser.add_argument("--workspaces", type=int, default=100)
    parser.add_argument("--bulk", action="store_true", help="use the larger shared/distinct/alias fixture instead")
    args = parser.parse_args()
    if min(args.samples, args.workers, args.workspaces) < 1:
        parser.error("counts must be positive")
    data, cases = bulk_fixtures() if args.bulk else fixtures(args.workspaces)
    evaluate, close = prepare(args.backend, data)
    try:
        rows = {name: measure(evaluate, items, args.samples, args.workers) for name, items in cases.items()}
    finally:
        close()
    assets = [*(AUTH / "app/policies").glob("*.rego"), AUTH / "assets/static-authz.yaml", AUTH / "assets/policy.wasm"]
    print(
        json.dumps(
            {
                "settings": vars(args),
                "python": sys.version,
                "platform": platform.platform(),
                "cpu_affinity": sorted(os.sched_getaffinity(0)) if hasattr(os, "sched_getaffinity") else None,
                "gomaxprocs": os.getenv("GOMAXPROCS"),
                "wasmtime": version("wasmtime"),
                "go_binding": version("opa-golib-python-bindings"),
                "data_sha256": fingerprint(data),
                "cases_and_expected_sha256": fingerprint(cases),
                "assets": {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in sorted(assets)},
                "rows": rows,
            },
            indent=2,
        )
    )


if __name__ == "__main__":
    main()
