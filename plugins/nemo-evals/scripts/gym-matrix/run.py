#!/usr/bin/env python3
# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Run the manual Gym regression matrix against a deployed NeMo Helix platform.

Run it with the same command before and after a Gym upgrade and compare which pairs pass. The script
copies the Gym package's configs and example datasets out of the given task image (or takes a
directory you already extracted), then hands them to pytest. See README.md for prerequisites.
"""

from __future__ import annotations

import argparse
import os
import subprocess
import sys
import tarfile
import tempfile
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[4]
TEST = "e2e/test_gym_resource_server_matrix.py::test_gym_pair_runs_as_evals_job"

# Runs inside the task image and writes a tar of what pair discovery and the cases read: each resources
# server's configs, requirements and example dataset, and each agent's requirements.
EXPORT_COMMAND = r"""
set -eu
for site_packages in /opt/gym-venv/lib/python*/site-packages; do
  if [ -d "$site_packages/resources_servers" ]; then
    cd "$site_packages"
    find resources_servers responses_api_agents -maxdepth 3 \
      \( -path '*/data/example.jsonl' -o -path '*/configs/*.yaml' -o -name requirements.txt \) -print0 \
      | tar --null -T - -cf -
    exit 0
  fi
done
echo "Gym resources_servers package not found in task image" >&2
exit 1
"""


def worker_count(value: str) -> int:
    """Parse the worker count, rejecting values outside what a single control plane handles well."""
    workers = int(value)
    if not 1 <= workers <= 16:
        raise argparse.ArgumentTypeError("must be between 1 and 16")
    return workers


def parse_args() -> argparse.Namespace:
    """Read the command line; one of ``--image`` and ``--gym-root`` is required."""
    parser = argparse.ArgumentParser(description=__doc__)
    source = parser.add_mutually_exclusive_group()
    source.add_argument(
        "--image",
        default=os.environ.get("NHX_GYM_TASKS_IMAGE"),
        help="image carrying the Gym the platform runs; the matrix reads Gym's pairs from it (env: NHX_GYM_TASKS_IMAGE)",
    )
    source.add_argument(
        "--gym-root",
        type=Path,
        help="an already-extracted Gym 'resources_servers' directory, instead of exporting one from --image",
    )
    parser.add_argument(
        "--workers",
        type=worker_count,
        default=worker_count(os.environ.get("NEMO_GYM_MATRIX_WORKERS", "1")),
        help="concurrent pytest workers and platform jobs (default: 1)",
    )
    parser.add_argument("--server", help="comma-separated pair IDs, resources servers, agent instances or components")
    parser.add_argument(
        "--tier",
        choices=("pinned", "all"),
        default="pinned",
        help="pinned: the checked-in regression pairs (default); all: every declared pair that is not skipped. "
        "Ignored with --server.",
    )
    parser.add_argument("--list", action="store_true", help="print the pairs and why any are skipped, then exit")
    args = parser.parse_args()
    if not args.image and not args.gym_root:
        parser.error("give --image (or set NHX_GYM_TASKS_IMAGE) or --gym-root")
    return args


def export_gym_package(image: str, destination: Path) -> Path:
    """Copy the image's resources-server configs and example datasets under ``destination``."""
    archive = destination / "gym-package.tar"
    with archive.open("wb") as output:
        subprocess.run(
            ["docker", "run", "--rm", "--entrypoint", "/bin/sh", image, "-c", EXPORT_COMMAND],
            check=True,
            stdout=output,
        )
    with tarfile.open(archive) as exported:
        exported.extractall(destination, filter="data")
    root = destination / "resources_servers"
    if not root.is_dir():
        raise RuntimeError(f"Gym resources servers were not exported from {image}")
    return root


def print_pairs(root: Path, selection: str, tier: str) -> None:
    """Print each pair the run would cover, marked RUN or SKIP with the reason, without running anything."""
    # The repo root is not on the path when the script is started by file name.
    sys.path.insert(0, str(REPO_ROOT))
    from e2e.gym_matrix.pairs import pairs_for_run

    pairs = pairs_for_run(root, requested=selection, tier=tier)
    runnable = [pair for pair in pairs if not pair.skip_reason]
    for pair in pairs:
        print(
            f"{'SKIP' if pair.skip_reason else 'RUN '}  {pair.id}"
            + (f"  -- {pair.skip_reason}" if pair.skip_reason else "")
        )
    print(f"\n{len(runnable)} to run, {len(pairs) - len(runnable)} skipped, {len(pairs)} declared")


def run_matrix(root: Path, args: argparse.Namespace) -> int:
    """Run the pytest module against the platform and return pytest's exit code."""
    # The job pods reach the platform through this URL, which differs from the one this machine uses.
    # A loopback address would point at the pod itself, so rewrite it to the Docker host.
    internal_base_url = os.environ.get("NHX_E2E_INTERNAL_BASE_URL", "http://host.docker.internal:8080")
    internal_base_url = internal_base_url.replace("://localhost", "://host.docker.internal")
    internal_base_url = internal_base_url.replace("://127.0.0.1", "://host.docker.internal")

    environment = os.environ.copy()
    environment.update(
        {
            "NHX_BASE_URL": os.environ.get("NHX_BASE_URL", "http://localhost:8080"),
            "NHX_E2E_INTERNAL_BASE_URL": internal_base_url,
            "NEMO_GYM_RUN_PLATFORM_MATRIX": "1",
            "NEMO_GYM_MATRIX_CASES": args.server or "",
            "NEMO_GYM_MATRIX_TIER": args.tier,
            "NEMO_GYM_RESOURCES_ROOT": str(root),
        }
    )
    pytest_args = [
        sys.executable,
        "-m",
        "pytest",
        TEST,
        "--run-e2e",
        "-n",
        str(args.workers),
        "--dist",
        "load",
        "-v",
        "-ra",
    ]
    return subprocess.run(pytest_args, cwd=REPO_ROOT, env=environment, check=False).returncode


def main() -> int:
    """Export the Gym package if needed, then list the pairs or run them."""
    args = parse_args()
    if sys.version_info[:2] != (3, 13):
        raise RuntimeError(f"Run this script with Python 3.13, not {sys.version.split()[0]}")

    with tempfile.TemporaryDirectory(prefix="nemo-gym-matrix-") as temporary_directory:
        root = args.gym_root or export_gym_package(args.image, Path(temporary_directory))
        if args.list:
            print_pairs(root, args.server or "", args.tier)
            return 0
        return run_matrix(root, args)


if __name__ == "__main__":
    raise SystemExit(main())
