# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Check that the per-process JSON reports are comparable and emit replica-level CSV."""

import csv
import json
import sys
from pathlib import Path


def summarize(directory: Path) -> None:
    writer = csv.writer(sys.stdout, lineterminator="\n")
    writer.writerow(
        (
            "suite",
            "python",
            "backend",
            "replica",
            "workers",
            "workload",
            "calls",
            "p50_ms",
            "p95_ms",
            "mean_ms",
            "requests_per_second",
        )
    )
    assets = None
    for suite, workers in [("single", 1), ("four", 4), ("bulk", 1)]:
        reference = None
        for minor in (12, 13, 14):
            for backend in ("wasmtime", "go"):
                for replica in (1, 2):
                    path = directory / f"{suite}-{minor}-{backend}-{replica}.json"
                    record = json.loads(path.read_text())
                    cfg = record["settings"]
                    python = record["python"].split()[0]
                    if (
                        not python.startswith(f"3.{minor}.")
                        or cfg["workers"] != workers
                        or cfg["backend"] != backend
                        or cfg["bulk"] != (suite == "bulk")
                    ):
                        raise ValueError(f"Mismatched run settings: {path}")
                    if assets is not None and record["assets"] != assets:
                        raise ValueError(f"Policy sources, data or WASM artifact changed: {path}")
                    assets = record["assets"]
                    signature = (
                        record["data_sha256"],
                        record["cases_and_expected_sha256"],
                        record["cpu_affinity"],
                        record["gomaxprocs"],
                        record["platform"],
                        cfg["samples"],
                        cfg["workspaces"],
                        record["wasmtime"],
                        record["go_binding"],
                        list(record["rows"]),
                    )
                    if reference is not None and signature != reference:
                        raise ValueError(f"Unmatched inputs or environment: {path}")
                    reference = signature
                    for workload, row in record["rows"].items():
                        if row["count"] != cfg["samples"] * workers:
                            raise ValueError(f"Wrong sample count: {path}: {workload}")
                        writer.writerow(
                            (
                                suite,
                                python,
                                backend,
                                replica,
                                workers,
                                workload,
                                row["count"],
                                *[f"{row[k]:.4f}" for k in ("p50_ms", "p95_ms", "mean_ms", "rps")],
                            )
                        )


if __name__ == "__main__":
    summarize(Path(sys.argv[1]))
