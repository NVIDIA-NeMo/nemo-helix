# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Pin the public name algorithm and scope separation."""

from hashlib import sha256

import pytest
from nemo_evals.taskset_runs.identifiers import (
    bundle_job_name,
    derive_run_id,
    is_run_name,
    member_name,
    task_job_name,
)


def test_identifiers_and_scope() -> None:
    """Pin deterministic names and ensure distinct scope inputs produce distinct IDs.

    Fixed workspace/caller/key tuples must match the null-separated hash contract;
    member and Job names must retain their formats and the exercised length bound.
    These assertions protect stable retries and avoid ambiguous component joins.
    """
    expected = "run-" + sha256(b"default\0user:alice\0sort-suite-ci-2026-10-05").hexdigest()[:16]
    assert derive_run_id("default", "user:alice", "sort-suite-ci-2026-10-05") == expected
    assert len(expected) == 20
    assert member_name(7) == "task-7"
    assert task_job_name(expected, 999) == f"{expected}-task-999"
    assert len(task_job_name(expected, 999)) <= 51
    scopes = [
        ("default", "user:alice", "key"),
        ("other", "user:alice", "key"),
        ("default", "user:bob", "key"),
        ("default", "user:alice", "other"),
        ("ab", "c", "d"),
        ("a", "bc", "d"),
    ]
    assert len({derive_run_id(*scope) for scope in scopes}) == len(scopes)


def test_only_a_run_id_is_a_run_name() -> None:
    """A run's own name is reserved; its task and bundle Jobs' names, near misses and Jobs' generated names aren't."""
    run = derive_run_id("default", "user:alice", "key")
    assert is_run_name(run)


@pytest.mark.parametrize(
    "name",
    [
        task_job_name(derive_run_id("default", "user:alice", "key"), 0),
        bundle_job_name(derive_run_id("default", "user:alice", "key"), 1),
        "run-0123456789abcde",  # 15 hex digits
        "run-0123456789abcdef0",  # 17
        "run-0123456789ABCDEF",  # upper case
        "nemo-evals-agent-evaluate-0123456789abcdef",  # as Jobs generates a name from the source
    ],
)
def test_other_names_are_not_run_names(name: str) -> None:
    assert not is_run_name(name)
