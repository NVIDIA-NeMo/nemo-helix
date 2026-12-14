# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Job-name rules for a stress run.

A job without ``output_location`` owns ``job-fileset-<name>``, and that
fileset name must fit in 63 characters. The job name itself is therefore
limited to 51.
"""

from __future__ import annotations

import re

JOB_NAME_MAX_LENGTH = 51
_TOKEN = re.compile(r"^[a-z](?:[a-z0-9]|-(?=[a-z0-9]))*$")


class NameError(ValueError):
    """A run key, step id, or job name violates the stress naming rules."""


def check_token(value: str, label: str) -> None:
    """Reject a token that is not a single-hyphen lowercase name."""
    if not _TOKEN.fullmatch(value):
        raise NameError(f"{label} {value!r} must be a lowercase name with single hyphens")


def job_name(run_key: str, step_id: str, index: int, count: int) -> str:
    """Return ``{run_key}-{step_id}-{index}`` padded so names sort in submit order."""
    width = max(len(str(count)), 1)
    name = f"{run_key}-{step_id}-{index:0{width}d}"
    check_token(name, "job name")
    if len(name) > JOB_NAME_MAX_LENGTH:
        raise NameError(f"job name {name!r} is {len(name)} characters; the maximum is {JOB_NAME_MAX_LENGTH}")
    return name


def step_prefix(run_key: str, step_id: str) -> str:
    """Server-side filter for finding candidates for a step."""
    return f"{run_key}-{step_id}-"


def matches_step(name: str, prefix: str) -> bool:
    suffix = name.removeprefix(prefix)
    return suffix != name and suffix.isascii() and suffix.isdecimal()


def run_prefix(run_key: str) -> str:
    """Prefix that matches every job in the run."""
    return f"{run_key}-"


def resource_name(run_key: str) -> str:
    """Workspace and fileset name for a run key. Both are kept across reruns."""
    name = f"stressr-{run_key}"
    check_token(name, "workspace")
    if len(name) > 63:
        raise NameError(f"workspace {name!r} exceeds 63 characters")
    return name


def union_workspace_names(run_key: str, counts: list[int]) -> list[str]:
    """Workspace names used by any of ``counts``, without repeating a name."""
    found: list[str] = []
    for count in counts:
        for name in workspace_names(run_key, count):
            if name not in found:
                found.append(name)
    return found


def workspace_names(run_key: str, count: int) -> list[str]:
    """Use disjoint names for single workspaces and numbered workspaces."""
    if count < 1:
        raise NameError("workspace count must be a positive integer")
    base = resource_name(run_key)
    if count == 1:
        return [base]
    names = [f"stressw-{run_key}-{index}" for index in range(1, count + 1)]
    for name in names:
        check_token(name, "workspace")
        if len(name) > 63:
            raise NameError(f"workspace {name!r} exceeds 63 characters")
    return names


def legacy_workspace_names(run_key: str, count: int) -> list[str]:
    primary = f"stress-{run_key}"
    return [primary] if count == 1 else [f"{primary}-{index}" for index in range(1, count + 1)]


def is_run_workspace(run_key: str, name: str) -> bool:
    legacy = f"stress-{run_key}"
    return name in {resource_name(run_key), legacy} or any(
        matches_step(name, prefix) for prefix in (f"stressw-{run_key}-", f"{legacy}-")
    )
