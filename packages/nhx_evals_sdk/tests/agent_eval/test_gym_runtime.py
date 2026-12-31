# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Tests for the Gym runner: content-hash identity, instruction rendering, task
discovery, and the rollout→trial fan-out — verified against a captured mcqa bundle.

Gym mutates ``responses_create_params`` and copies only a fixed allowlist of row
keys onto results, so ``_ng_task_index`` is the only surviving join. The runner
*assigns* that index in a materialized dataset rather than inferring it; these
tests lock that behaviour in (including against the real captured output)."""

from __future__ import annotations

import asyncio
import io
import json
import logging
import math
import os
import re
import shlex
import shutil
import signal
import socket
import sys
import traceback
from collections import Counter, deque
from collections.abc import AsyncGenerator, Sequence
from contextlib import asynccontextmanager, suppress
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, Mock

import httpx
import psutil
import pytest
from nhx_evals_sdk.agent_eval.runtimes.gym import (
    GymAgentTaskRunner,
    GymRewardMetric,
    GymRuntimeConfig,
    discover_gym_tasks,
    validate_gym_task_row,
)
from nhx_evals_sdk.agent_eval.runtimes.gym import process as gym_process
from nhx_evals_sdk.agent_eval.runtimes.gym.config import (
    _flatten_overrides,
    hydra_scalar,
    model_call_capture_dir,
    selection_args,
)
from nhx_evals_sdk.agent_eval.runtimes.gym.dataset import (
    _canonical_row_hash,
    _content_text,
    _render_instruction,
    materialize_dataset,
    source_datasets,
)
from nhx_evals_sdk.agent_eval.runtimes.gym.process import (
    LOG_TAIL_LINES,
    drain_pumps,
    gym_executable,
    gym_invocation_env,
    installed_gym_revision,
    is_gym_0_7,
    pending_servers,
    pump_stream,
)
from nhx_evals_sdk.agent_eval.runtimes.gym.records import GYM_0_7_KEY, NG_ATTEMPT_INDEX, NG_ROLLOUT_INDEX, NG_TASK_INDEX
from nhx_evals_sdk.agent_eval.runtimes.gym.results import (
    _INPUT_TOKEN_KEYS,
    _TOKEN_USAGE_KEYS,
    AGENT_NEVER_RAN_ERROR_TYPE,
    EMPTY_CAPTURE_ERROR_TYPE,
    GYM_FAILURE_RECORD,
    SCORED_OUTSIDE_HELIX,
    _agent_never_ran,
    _aggregate_metrics_path_for,
    _usage_measurements,
    _warn_invalid_usage_counts,
    ensure_fresh_output,
    read_run_aggregations,
    require_full_coverage,
    rollout_failure,
    selected_reward,
    trials_from_rollouts,
)
from nhx_evals_sdk.agent_eval.runtimes.gym.runtime import FIRST_ERROR_CONTEXT_LINES, FIRST_ERROR_LINE_MAX_CHARS
from nhx_evals_sdk.agent_eval.tasks import AgentEvalTask
from nhx_evals_sdk.agent_eval.trials import (
    UNKNOWN_ERROR_TYPE,
    AgentEvalTrial,
    AgentEvalTrialStatus,
    TrialError,
    TrialMeasurements,
)
from nhx_evals_sdk.metrics.protocol import CandidateOutput, DatasetRow, MetricInput
from nhx_evals_sdk.values import SecretRef
from nhx_evals_sdk.values.evidence import EVIDENCE_FORMAT_ATIF, EVIDENCE_FORMAT_OTLP, EVIDENCE_TRACE
from nhx_evals_sdk.values.otlp import final_output_text
from pydantic import ValidationError

from packages.nhx_evals_sdk.tests.agent_eval._otlp_testkit import write_answer_trace

_GYM_RESULTS_LOG = "nhx_evals_sdk.agent_eval.runtimes.gym.results"
_PROJECTED_ANSWER = "The projected answer."

FIXTURES = Path(__file__).parent / "fixtures"
EXAMPLE = FIXTURES / "gym_mcqa_example.jsonl"
ROLLOUTS = FIXTURES / "gym_mcqa_rollouts.jsonl"


def _rows(path: Path) -> list[dict]:
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def _trace(trial: AgentEvalTrial) -> object:
    assert trial.evidence is not None
    return trial.evidence.descriptors[EVIDENCE_TRACE].data


def _index_map(tasks: list, tmp_path: Path) -> tuple[list[str], dict[int, str]]:
    """Materialize ``tasks`` the way the runner does, returning (task ids in order, index->id map)."""
    index_map = materialize_dataset(tasks, tmp_path / "gym_input.jsonl")
    return [task.id for task in tasks], index_map


def test_canonical_row_hash_is_stable_and_ignores_runtime_fields() -> None:
    base = {"responses_create_params": {"input": "q"}, "expected_answer": "A"}
    digest = _canonical_row_hash(base)
    # runtime-injected index fields do not perturb the hash
    assert _canonical_row_hash({**base, "_ng_task_index": 3, "_ng_rollout_index": 1}) == digest
    # key order does not matter
    assert _canonical_row_hash({"expected_answer": "A", "responses_create_params": {"input": "q"}}) == digest
    # a real content change yields a new id
    assert _canonical_row_hash({**base, "expected_answer": "B"}) != digest


def test_render_instruction_from_string_messages_and_parts() -> None:
    assert _render_instruction({"input": "hello"}) == "hello"
    assert _render_instruction({"input": [{"role": "user", "content": "pick A or B"}]}) == "pick A or B"
    assert _render_instruction({"instructions": "be brief", "input": "q"}) == "be brief\n\nq"
    parts = {"input": [{"role": "user", "content": [{"type": "input_text", "text": "part"}]}]}
    assert _render_instruction(parts) == "part"


def test_render_instruction_is_empty_rather_than_fatal_when_the_row_carries_no_prompt() -> None:
    # A whole class of Gym environments ships `{"input": []}` and materializes the prompt elsewhere.
    # Rendering must report "no prompt", not fail the dataset.
    assert _render_instruction({"input": ""}) == ""
    assert _render_instruction({"input": []}) == ""
    assert _render_instruction({}) == ""


@pytest.mark.parametrize(
    ("name", "row"),
    [
        # Shapes taken verbatim from the five affected environments' data/example.jsonl.
        ("gdpval", {"responses_create_params": {"input": []}, "task_id": "83d10b06", "prompt": "You are an auditor…"}),
        (
            "legal_agent_bench",
            {
                "agent_ref": {"name": "legal_agent_bench_harbor_agent", "type": "responses_api_agents"},
                "instance_id": "legal_agent_bench::corporate-ma__analyze-tsa-markup",
                "responses_create_params": {"input": [], "temperature": 1.0, "top_p": 0.95},
            },
        ),
        ("aviary", {"task_idx": 0, "responses_create_params": {"input": []}, "agent_ref": {"name": "gsm8k_aviary"}}),
        ("scicode", {"responses_create_params": {"input": []}, "problem_id": "10", "sub_steps": [{"step": "10.1"}]}),
        ("toolsandbox", {"task_idx": 0, "responses_create_params": {"input": []}}),
    ],
)
def test_discover_gym_tasks_ingests_rows_with_no_prompt(name: str, row: dict, tmp_path: Path) -> None:
    # These environments could not be ingested at all — discovery raised before a run began.
    dataset = tmp_path / f"{name}.jsonl"
    dataset.write_text(json.dumps(row) + "\n", encoding="utf-8")

    (task,) = discover_gym_tasks(dataset)

    # No instruction is *absent*, not empty: agent_prompt() must still refuse to run an agent on nothing.
    assert "instruction" not in task.inputs
    with pytest.raises(ValueError, match="has no instruction"):
        task.agent_prompt()
    # ...but everything the Gym path actually needs survives: the row round-trips whole.
    assert task.inputs["gym_row"] == row["responses_create_params"]
    assert task.metadata["gym_row_extras"] == {k: v for k, v in row.items() if k != "responses_create_params"}


def test_promptless_rows_still_hash_distinctly(tmp_path: Path) -> None:
    # Identity is the whole row, so rows differing only in a field the runner ignores (`task_idx` for
    # aviary/toolsandbox, `instance_id` for legal_agent_bench) must remain distinct tasks — otherwise a
    # promptless dataset would collapse into a single task.
    dataset = tmp_path / "toolsandbox.jsonl"
    dataset.write_text(
        "\n".join(json.dumps({"task_idx": idx, "responses_create_params": {"input": []}}) for idx in range(5)) + "\n",
        encoding="utf-8",
    )
    tasks = discover_gym_tasks(dataset)
    assert len({task.id for task in tasks}) == 5
    # and they re-materialize into the five rows Gym will read, each with its own index
    index_map = materialize_dataset(tasks, tmp_path / "gym_input.jsonl")
    rows = _rows(tmp_path / "gym_input.jsonl")
    assert [row["task_idx"] for row in rows] == [0, 1, 2, 3, 4]
    assert index_map == {index: task.id for index, task in enumerate(tasks)}


def test_discover_gym_tasks_reports_how_many_rows_had_no_prompt(tmp_path: Path, caplog) -> None:
    dataset = tmp_path / "mixed.jsonl"
    dataset.write_text(
        json.dumps({"responses_create_params": {"input": "answer me"}})
        + "\n"
        + json.dumps({"task_idx": 0, "responses_create_params": {"input": []}})
        + "\n",
        encoding="utf-8",
    )
    with caplog.at_level(logging.INFO):
        tasks = discover_gym_tasks(dataset)
    assert [("instruction" in task.inputs) for task in tasks] == [True, False]
    assert "1 of 2 task(s)" in caplog.text
    assert "carry no prompt" in caplog.text


@pytest.mark.parametrize("row", [{"task_idx": 0}, {"responses_create_params": None}, {"responses_create_params": []}])
def test_discover_gym_tasks_still_requires_responses_create_params(row: dict, tmp_path: Path) -> None:
    # Gym indexes into this key unconditionally, so a row without a usable one must be rejected at
    # discovery rather than crashing `gym eval run` after the servers are up. All three non-mapping
    # shapes are covered deliberately: a check of `params is None` alone would pass the missing-key
    # case while letting a list through to fail deep inside Gym.
    dataset = tmp_path / "bad_params.jsonl"
    dataset.write_text(json.dumps(row) + "\n", encoding="utf-8")
    with pytest.raises(ValueError, match=r"bad_params\.jsonl:1: row has no 'responses_create_params' mapping"):
        discover_gym_tasks(dataset)


def test_native_gym_taskset_rows_are_refused_until_supported(tmp_path: Path) -> None:
    # Gym routes a `task_id` mapping with `task_input` as a native episode, which the runner cannot score yet.
    params = {"input": [{"role": "user", "content": "hi"}]}
    native = {"responses_create_params": params, "task_id": {"taskset": "suite", "id": "t1"}, "task_input": {}}
    dataset = tmp_path / "native.jsonl"
    dataset.write_text(json.dumps(native) + "\n", encoding="utf-8")
    with pytest.raises(ValueError, match=r"native\.jsonl:1: row is a native Gym taskset row"):
        discover_gym_tasks(dataset)

    # A stored or hand-built task is refused before submission and materialization too.
    extras = {key: value for key, value in native.items() if key != "responses_create_params"}
    with pytest.raises(ValueError, match=r"task 'stored' is a native Gym taskset row"):
        validate_gym_task_row(task_id="stored", inputs={"gym_row": params}, metadata={"gym_row_extras": extras})

    # A flat row's scalar task_id is ordinary data.
    flat = tmp_path / "flat.jsonl"
    flat.write_text(json.dumps({"responses_create_params": params, "task_id": "t1"}) + "\n", encoding="utf-8")
    assert len(discover_gym_tasks(flat)) == 1


def test_discover_gym_tasks_from_example_fixture() -> None:
    tasks = discover_gym_tasks(EXAMPLE)
    assert len(tasks) == len(_rows(EXAMPLE))
    assert len({task.id for task in tasks}) == len(tasks)  # unique ids
    for task in tasks:
        assert re.fullmatch(r"gym-[0-9a-f]{59}", task.id)  # a valid platform entity name
        assert task.inputs["instruction"]  # non-empty instruction
        assert task.metadata["gym_dataset_path"].endswith("gym_mcqa_example.jsonl")
        assert [type(metric).__name__ for metric in task.metrics] == ["GymRewardMetric"]


def test_materialize_dataset_stamps_task_index_and_returns_total_map(tmp_path: Path) -> None:
    # The runner assigns _ng_task_index rather than inferring it: every task gets exactly one row,
    # stamped with its own index, and the returned map covers all of them.
    tasks = discover_gym_tasks(EXAMPLE)
    dest = tmp_path / "gym_input.jsonl"
    index_map = materialize_dataset(tasks, dest)
    rows = _rows(dest)
    assert len(rows) == len(tasks)
    assert [row[NG_TASK_INDEX] for row in rows] == list(range(len(tasks)))
    assert index_map == {index: task.id for index, task in enumerate(tasks)}
    # the full source row is carried through so Gym's verifier still sees its non-prompt fields
    assert all("responses_create_params" in row for row in rows)
    # Gym assigns the rollout index per attempt; ours must not be present to be honored/overridden
    assert all(NG_ROLLOUT_INDEX not in row for row in rows)


def test_materialize_dataset_subsets_to_requested_tasks(tmp_path: Path) -> None:
    # Running a subset must hand Gym only that subset — otherwise Gym rolls out (and bills for) rows
    # whose trials we would then discard.
    tasks = discover_gym_tasks(EXAMPLE)
    subset = [tasks[3], tasks[1]]
    index_map = materialize_dataset(subset, tmp_path / "gym_input.jsonl")
    assert index_map == {0: tasks[3].id, 1: tasks[1].id}
    assert len(_rows(tmp_path / "gym_input.jsonl")) == 2


def test_materialize_dataset_overrides_preassigned_task_index(tmp_path: Path) -> None:
    # Codex's example 1: a dataset that already carries out-of-order _ng_task_index values. Gym honors
    # a pre-stamped index, so leaving the source values in place would swap trials between tasks. Our
    # stamp must be authoritative, and the map must agree with it.
    dataset = tmp_path / "preindexed.jsonl"
    dataset.write_text(
        json.dumps({NG_TASK_INDEX: 1, "responses_create_params": {"input": "What is 2 + 2?"}})
        + "\n"
        + json.dumps({NG_TASK_INDEX: 0, "responses_create_params": {"input": "What is France's capital?"}})
        + "\n",
        encoding="utf-8",
    )
    tasks = discover_gym_tasks(dataset)
    index_map = materialize_dataset(tasks, tmp_path / "gym_input.jsonl")
    rows = _rows(tmp_path / "gym_input.jsonl")
    assert [row[NG_TASK_INDEX] for row in rows] == [0, 1]  # source values discarded
    # index 0 is the math row (first in file order), index 1 the capital row
    assert "2 + 2" in json.dumps(rows[0]["responses_create_params"])
    assert index_map[0] == tasks[0].id and index_map[1] == tasks[1].id

    # ...and the join round-trips: Gym echoing our stamps attributes each rollout to the right task.
    bundle = tmp_path / "rollouts.jsonl"
    bundle.write_text(
        json.dumps({NG_TASK_INDEX: 1, NG_ROLLOUT_INDEX: 0, "response": "Lyon", "reward": 0.0})
        + "\n"
        + json.dumps({NG_TASK_INDEX: 0, NG_ROLLOUT_INDEX: 0, "response": "4", "reward": 1.0})
        + "\n",
        encoding="utf-8",
    )
    trials = trials_from_rollouts(bundle, tasks, index_map, run_id="default-run")
    responses = {trial.task_id: (trial.output.response if trial.output else None) for trial in trials}
    rewards = {trial.task_id: trial.metadata["reward"] for trial in trials}
    assert responses[tasks[0].id] == "4"  # the math task got the math answer, not the capital task's
    assert rewards[tasks[0].id] == 1.0
    assert responses[tasks[1].id] == "Lyon"


def test_serialization_variant_rows_collapse_without_index_drift(tmp_path: Path) -> None:
    # Codex's example 2: two rows with identical JSON *values* but different serialization. Gym's own
    # fallback dedup keys off raw line text and would assign two indices; ours collapses them to one
    # task. Because we now stamp the index ourselves, Gym never gets the chance to disagree.
    dataset = tmp_path / "variants.jsonl"
    dataset.write_text(
        '{"responses_create_params":{"input":"Choose A"},"expected":"A"}\n'
        '{ "expected": "A", "responses_create_params": { "input": "Choose A" } }\n',
        encoding="utf-8",
    )
    tasks = discover_gym_tasks(dataset)
    assert len(tasks) == 1  # same content -> same task
    index_map = materialize_dataset(tasks, tmp_path / "gym_input.jsonl")
    assert index_map == {0: tasks[0].id}
    assert len(_rows(tmp_path / "gym_input.jsonl")) == 1  # Gym is handed one row, so it emits one index


def test_discover_gym_tasks_warns_on_duplicate_rows(tmp_path: Path, caplog) -> None:
    # Repeated attempts are num_repeats, not row duplication. Duplicates collapse (identity is content)
    # and must be reported rather than silently swallowed.
    dataset = tmp_path / "dupes.jsonl"
    row = json.dumps({"responses_create_params": {"input": "same question"}})
    dataset.write_text(row + "\n" + row + "\n", encoding="utf-8")
    with caplog.at_level(logging.WARNING):
        tasks = discover_gym_tasks(dataset)
    assert len(tasks) == 1
    assert "duplicate row" in caplog.text
    assert "num_repeats" in caplog.text


def _write_rows(path: Path, *lines: str) -> Path:
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


def _row(question: str, **extras: object) -> str:
    return json.dumps({"responses_create_params": {"input": question}, **extras})


def test_discover_gym_tasks_content_does_not_depend_on_the_file_name(tmp_path: Path) -> None:
    # A row shared by two golden files must be one task, or each file's snapshot would revise the
    # other's: nothing about the file may leak into task content except the local path stamp.
    first = discover_gym_tasks(_write_rows(tmp_path / "golden-a.jsonl", _row("q1"), _row("q2")))
    second = discover_gym_tasks(_write_rows(tmp_path / "golden-b.jsonl", _row("q2"), _row("q1")))

    def content(task: AgentEvalTask) -> tuple:
        metadata = {key: value for key, value in task.metadata.items() if key != "gym_dataset_path"}
        return task.id, task.intent, task.inputs, metadata

    assert sorted(map(content, first)) == sorted(map(content, second))
    assert {task.intent for task in first} == {"Gym row"}


def test_discover_gym_tasks_reads_a_stream_like_the_file(tmp_path: Path) -> None:
    dataset = _write_rows(tmp_path / "golden.jsonl", _row("q1"), "", _row("q2"))
    from_file = discover_gym_tasks(dataset)
    from_stream = discover_gym_tasks(io.BytesIO(dataset.read_bytes()), name="ws/fs#golden.jsonl")
    assert [(t.id, t.inputs) for t in from_stream] == [(t.id, t.inputs) for t in from_file]
    # Only a path is stamped: a stream has no local location worth recording.
    assert "gym_dataset_path" not in from_stream[0].metadata
    with pytest.raises(ValueError, match=r"ws/fs#golden\.jsonl:2: malformed JSON"):
        discover_gym_tasks(io.BytesIO(b'{"responses_create_params": {}}\n{bad\n'), name="ws/fs#golden.jsonl")


def test_discover_gym_tasks_stops_at_the_row_limit() -> None:
    rows = (_row(f"q{i}") for i in range(3))

    class Lines:
        """Fails the test if discovery reads past the row that breaks the limit."""

        def __iter__(self):
            for index, row in enumerate(rows):
                assert index < 3
                yield f"{row}\n".encode()
            raise AssertionError("read past the limit")

    with pytest.raises(ValueError, match=r"x:3: more than the 2-row limit"):
        discover_gym_tasks(Lines(), name="x", max_rows=2)


#: The platform's entity-name rule, which every task id must satisfy to be stored.
ENTITY_NAME = re.compile(r"^[a-z](?!.*--)[a-z0-9\-@.+_]{1,62}(?<!-)$")


def _keyed_ids(*rows: dict, prefix: str = "gold") -> list[str]:
    lines = b"".join(json.dumps(row).encode() + b"\n" for row in rows)
    return [t.id for t in discover_gym_tasks(io.BytesIO(lines), name="x", id_field="uid", id_prefix=prefix)]


@pytest.mark.parametrize("prefix", ["g", "gold", "golden12"])
def test_keyed_ids_fill_a_valid_entity_name(prefix: str) -> None:
    [task_id] = _keyed_ids({"uid": "t1", "responses_create_params": {"input": "q"}}, prefix=prefix)
    assert task_id.startswith(f"{prefix}-")
    assert len(task_id) == 63
    assert ENTITY_NAME.fullmatch(task_id)


def test_a_keyed_id_depends_only_on_the_key() -> None:
    before, other = _keyed_ids(
        {"uid": "t1", "responses_create_params": {"input": "q"}, "expected_answer": "A"},
        {"uid": "t2", "responses_create_params": {"input": "q"}, "expected_answer": "A"},
    )
    [after] = _keyed_ids({"uid": "t1", "responses_create_params": {"input": "edited"}, "expected_answer": "B"})
    assert before == after != other
    # The key is hashed as JSON, so a number and its string are different keys.
    assert _keyed_ids({"uid": 1, "responses_create_params": {}}) != _keyed_ids(
        {"uid": "1", "responses_create_params": {}}
    )


@pytest.mark.parametrize(
    ("kwargs", "message"),
    [
        ({"id_field": "uid"}, "go together"),
        ({"id_prefix": "gold"}, "go together"),
        ({"id_field": "uid", "id_prefix": "golden123"}, "1-8 characters"),
        ({"id_field": "uid", "id_prefix": "g-x"}, "1-8 characters"),
        ({"id_field": "uid", "id_prefix": "Gold"}, "1-8 characters"),
        ({"id_field": "uid", "id_prefix": "gym"}, "reserved"),
    ],
)
def test_keyed_ids_need_both_fields_and_a_valid_prefix(kwargs: dict, message: str) -> None:
    with pytest.raises(ValueError, match=message):
        discover_gym_tasks(io.BytesIO(b'{"uid": "t1", "responses_create_params": {}}\n'), name="x", **kwargs)


@pytest.mark.parametrize(
    ("raw", "message"),
    [
        # The bad line follows a valid line and a blank one, so the number must be the file's line.
        (b'{"responses_create_params": {"input": "q"}}\n\n{not json}\n', r"rows\.jsonl:3: malformed JSON"),
        (b"[1, 2]\n", r"rows\.jsonl:1: expected a JSON object, got list"),
        (b"null\n", r"rows\.jsonl:1: expected a JSON object, got null"),
        (b'"text"\n', r"rows\.jsonl:1: expected a JSON object, got str"),
        (b'{"responses_create_params": {"input": "q"}}\n\xff\xfe\n', r"rows\.jsonl:2: line is not valid UTF-8"),
    ],
)
def test_discover_gym_tasks_names_the_line_of_a_bad_row(tmp_path: Path, raw: bytes, message: str) -> None:
    dataset = tmp_path / "rows.jsonl"
    dataset.write_bytes(raw)
    with pytest.raises(ValueError, match=message):
        discover_gym_tasks(dataset)


def test_materialize_dataset_reports_empty_task_list(tmp_path: Path) -> None:
    # The empty case used to surface as a confusing "needs a dataset path" from the provenance helper.
    with pytest.raises(ValueError, match="no tasks to run"):
        materialize_dataset([], tmp_path / "gym_input.jsonl")


def test_materialize_dataset_rejects_duplicate_tasks(tmp_path: Path) -> None:
    tasks = discover_gym_tasks(EXAMPLE)
    with pytest.raises(ValueError, match="more than once"):
        materialize_dataset([tasks[0], tasks[0]], tmp_path / "gym_input.jsonl")


def test_materialize_dataset_requires_source_rows(tmp_path: Path) -> None:
    # Tasks not built by discover_gym_tasks can't be re-materialized; fail before launching Gym.
    tasks = discover_gym_tasks(EXAMPLE)
    no_extras = tasks[0].model_copy(update={"metadata": {"gym_dataset_path": str(EXAMPLE)}})
    with pytest.raises(ValueError, match="gym_row_extras"):
        materialize_dataset([no_extras], tmp_path / "gym_input.jsonl")
    # the other half of the split is equally required
    no_params = tasks[0].model_copy(update={"inputs": {k: v for k, v in tasks[0].inputs.items() if k != "gym_row"}})
    with pytest.raises(ValueError, match="gym_row"):
        materialize_dataset([no_params], tmp_path / "gym_input.jsonl")


def test_content_text_warns_on_unsupported_shape(caplog) -> None:
    # A populated content in an unexpected shape means prompt text is being dropped -> warn.
    with caplog.at_level(logging.WARNING):
        assert _content_text({"unexpected": "mapping"}) == ""
    assert "unsupported type" in caplog.text
    # a missing content is unremarkable and must stay quiet
    caplog.clear()
    with caplog.at_level(logging.WARNING):
        assert _content_text(None) == ""
    assert caplog.text == ""


def test_trials_fan_out_one_per_attempt(tmp_path: Path) -> None:
    tasks = discover_gym_tasks(EXAMPLE)
    ordered, index_map = _index_map(tasks, tmp_path)
    # synthesize a bundle: the first 2 tasks (indices 0,1) x 2 attempts, joined via _ng_task_index
    records = [
        {NG_TASK_INDEX: index, NG_ROLLOUT_INDEX: attempt, "reward": float(attempt), "response": {"ok": True}}
        for index in (0, 1)
        for attempt in range(2)  # num_repeats = 2
    ]
    bundle = tmp_path / "rollouts.jsonl"
    bundle.write_text("\n".join(json.dumps(record) for record in records) + "\n", encoding="utf-8")

    trials = trials_from_rollouts(bundle, tasks, index_map, run_id="default-run")
    assert len(trials) == 4  # 2 tasks x 2 attempts
    assert len({trial.id for trial in trials}) == 4  # distinct trial ids
    assert {trial.task_id for trial in trials} == {ordered[0], ordered[1]}  # attributed via _ng_task_index
    assert set(Counter(trial.task_id for trial in trials).values()) == {2}  # 2 trials per task
    assert {trial.metadata["reward"] for trial in trials} == {0.0, 1.0}


def test_trials_raise_on_unstamped_task_index(tmp_path: Path) -> None:
    # Every row Gym read carried an index we stamped, so an index we never issued means Gym reassigned
    # them instead of honoring ours. Attributing it would be a silent mis-join -> fail loudly.
    tasks = discover_gym_tasks(EXAMPLE)
    _ordered, index_map = _index_map(tasks, tmp_path)
    bundle = tmp_path / "rollouts.jsonl"
    bundle.write_text(json.dumps({NG_TASK_INDEX: 999, "reward": 1.0}) + "\n", encoding="utf-8")  # out of range
    with pytest.raises(ValueError):
        trials_from_rollouts(bundle, tasks, index_map, run_id="default-run")


def test_failures_sidecar_yields_failed_trials(tmp_path: Path) -> None:
    # Gym writes failed attempts to a *_failures.jsonl sidecar, not rollouts.jsonl. They must surface
    # as FAILED trials (counted + diagnosed), not vanish.
    tasks = discover_gym_tasks(EXAMPLE)
    ordered, index_map = _index_map(tasks, tmp_path)
    bundle = tmp_path / "rollouts.jsonl"
    bundle.write_text(
        json.dumps(
            {
                NG_TASK_INDEX: 0,
                NG_ROLLOUT_INDEX: 0,
                "reward": 1.0,
                "response": {"usage": {"input_tokens": 8, "output_tokens": 2}},
            }
        )
        + "\n",
        encoding="utf-8",
    )
    failures = tmp_path / "rollouts_failures.jsonl"
    failures.write_text(
        json.dumps(
            {
                NG_TASK_INDEX: 1,
                NG_ROLLOUT_INDEX: 0,
                "error": "boom",
                "response": {"usage": {"prompt_tokens": 4, "completion_tokens": 1}},
            }
        )
        + "\n",
        encoding="utf-8",
    )
    trials = trials_from_rollouts(bundle, tasks, index_map, run_id="default-run")
    by_status = {trial.task_id: trial.status for trial in trials}
    assert by_status[ordered[0]] == AgentEvalTrialStatus.COMPLETED
    assert by_status[ordered[1]] == AgentEvalTrialStatus.FAILED
    failed = next(trial for trial in trials if trial.status == AgentEvalTrialStatus.FAILED)
    completed = next(trial for trial in trials if trial.status == AgentEvalTrialStatus.COMPLETED)
    assert completed.measurements.total_tokens == 10
    assert failed.measurements.total_tokens == 5
    assert failed.metadata["reward"] is None
    assert failed.metadata["gym_failure"] == "boom"
    assert failed.metadata[GYM_FAILURE_RECORD] == {"error": "boom"}


@pytest.mark.parametrize(
    ("failure", "error"),
    [
        pytest.param(
            {
                "_ng_failure_class": "agent_run_error",
                "_ng_failure_type": "ClientResponseError",
                "_ng_failure_message": "500, message='Internal Server Error'",
                "_ng_failure_http_status": 500,
                "_ng_failure_response_body": json.dumps("RuntimeError('NeMo Fabric invocation failed: overloaded')"),
            },
            TrialError(
                type="ClientResponseError",
                message="500, message='Internal Server Error'\n"
                "RuntimeError('NeMo Fabric invocation failed: overloaded')",
            ),
            id="gym-0.6-request-failure",
        ),
        pytest.param(
            {
                "_ng_failure_class": "agent_request_failed",
                "_ng_failure_type": "ClientResponseError",
                "_ng_failure_message": "502, message='Bad Gateway'",
                "_ng_failure_http_status": 502,
                "_ng_failure_response_body": "<html>Bad Gateway</html>",
            },
            TrialError(type="ClientResponseError", message="502, message='Bad Gateway'\n<html>Bad Gateway</html>"),
            id="gateway-page",
        ),
        pytest.param(
            {
                "_ng_failure_class": "agent_run_error",
                "_ng_failure_type": "ClientResponseError",
                "_ng_failure_message": "404, message='Not Found'",
                "_ng_failure_http_status": 404,
                "_ng_failure_response_body": '{"detail": "Not Found"}',
            },
            TrialError(type="ClientResponseError", message='404, message=\'Not Found\'\n{"detail": "Not Found"}'),
            id="json-object-reply",
        ),
        pytest.param(
            {
                "_ng_failure_class": "agent_request_failed",
                "_ng_failure_type": "TimeoutError",
                "_ng_failure_message": "TimeoutError()",
                "_ng_failure_http_status": None,
                "_ng_failure_response_body": None,
            },
            TrialError(type="TimeoutError", message="TimeoutError()"),
            id="gym-0.6-timeout",
        ),
        pytest.param(
            {
                "_ng_failure_class": "environment_server_failed",
                "_ng_failure_terminal": False,
                "_ng_failure_message": "sandbox unreachable",
                "_ng_failure_stage": "agent",
            },
            TrialError(type="environment_server_failed", message="sandbox unreachable"),
            id="gym-0.7-environment-server",
        ),
        pytest.param(
            {"_ng_failure_class": "agent_run_error", "_ng_failure_response_body": json.dumps("ValueError('x')")},
            TrialError(type="agent_run_error", message="ValueError('x')"),
            id="reply-without-message",
        ),
        pytest.param(
            {"_ng_failure_class": "agent_run_error", "_ng_failure_response_body": "503"},
            TrialError(type="agent_run_error", message="503"),
            id="json-scalar-reply",
        ),
        pytest.param(
            {"_ng_failure_class": "judge_failed", "_ng_failure_judge_error": "judge 503"},
            TrialError(type="judge_failed", message="judge 503"),
            id="gym-0.5-judge-failsafe",
        ),
        pytest.param(
            {"_ng_failure_class": "transient", "error_message": "rate limited"},
            TrialError(type="transient", message="rate limited"),
            id="agent-error-message",
        ),
        pytest.param(
            {"error": "boom", "_ng_failure_message": "gym"},
            TrialError(type=UNKNOWN_ERROR_TYPE, message="boom\ngym"),
            id="every-message-kept",
        ),
        pytest.param(
            {"error": "boom", "error_message": " boom "},
            TrialError(type=UNKNOWN_ERROR_TYPE, message="boom"),
            id="repeat-dropped",
        ),
        pytest.param(
            {"_ng_failure_type": " ", "_ng_failure_class": 7, "error": 503, "exception": []},
            TrialError(type=UNKNOWN_ERROR_TYPE),
            id="odd-diagnostic",
        ),
        pytest.param(
            {"error": {"status": 503}, "_ng_failure_type": "ClientResponseError", "_ng_failure_message": "503"},
            TrialError(type="ClientResponseError", message='{"status": 503}\n503'),
            id="structured-agent-error-kept",
        ),
    ],
)
def test_a_failed_attempt_keeps_its_diagnostic_and_model_calls(
    tmp_path: Path, failure: dict[str, Any], error: TrialError
) -> None:
    # Gym records why an attempt failed and captures the model calls it made first. The FAILED trial
    # must carry both, not only the sidecar every failure shares.
    tasks = discover_gym_tasks(EXAMPLE)
    _, index_map = _index_map(tasks, tmp_path)
    bundle = tmp_path / "rollouts.jsonl"
    bundle.write_text("", encoding="utf-8")
    failures = tmp_path / "rollouts_failures.jsonl"
    failures.write_text(json.dumps({NG_TASK_INDEX: 0, NG_ROLLOUT_INDEX: 0, **failure}) + "\n", encoding="utf-8")
    captures = model_call_capture_dir(tmp_path)
    captures.mkdir(parents=True)
    (captures / "0-0.capture.jsonl").write_text(json.dumps({"model_call_id": "c0"}) + "\n", encoding="utf-8")

    (trial,) = trials_from_rollouts(bundle, tasks, index_map, capture_dir=captures, run_id="default-run")

    assert trial.error == error
    # The record keeps every diagnostic verbatim, including what the error drops or is too odd to hold.
    assert trial.metadata[GYM_FAILURE_RECORD] == failure
    assert trial.evidence is not None
    # No OTLP trace: that would move publication off the ATIF fallback, which records the agent identity.
    assert trial.evidence.descriptors.keys() == {"rollout_failures", "ng_trajectory"}
    assert trial.evidence.require("rollout_failures").ref == str(failures)


def test_ensure_fresh_output_rejects_reused_dir(tmp_path: Path) -> None:
    # Gym appends to the failures sidecar, so a directory already holding one must be refused
    # (rather than cleared) to avoid mixing runs / clobbering prior results.
    rollouts = tmp_path / "rollouts.jsonl"
    (tmp_path / "rollouts_failures.jsonl").write_text("{}\n", encoding="utf-8")
    with pytest.raises(FileExistsError):
        ensure_fresh_output(rollouts)


def test_ensure_fresh_output_allows_clean_dir(tmp_path: Path) -> None:
    ensure_fresh_output(tmp_path / "rollouts.jsonl")  # no prior artifacts -> no raise


def test_source_datasets_is_provenance_only_and_never_raises() -> None:
    # The dataset path no longer drives execution — Gym reads the materialized file, built from the
    # tasks themselves. So mixing datasets in one run is now legitimate (the materialized dataset is
    # the union) and this summary must not gate the run; it only labels a log line.
    tasks = discover_gym_tasks(EXAMPLE)
    assert "gym_mcqa_example.jsonl" in source_datasets(tasks)
    other = tasks[0].model_copy(update={"metadata": {**tasks[0].metadata, "gym_dataset_path": "/other/ds.jsonl"}})
    summary = source_datasets([*tasks, other])  # must not raise
    assert "gym_mcqa_example.jsonl" in summary and "/other/ds.jsonl" in summary
    # tasks with no stamped path at all are fine too — the run does not depend on it
    unstamped = tasks[0].model_copy(
        update={"metadata": {k: v for k, v in tasks[0].metadata.items() if k != "gym_dataset_path"}}
    )
    assert source_datasets([unstamped])


def test_materialize_dataset_reassembles_row_without_storing_params_twice(tmp_path: Path) -> None:
    # The task already carries responses_create_params under inputs['gym_row']; gym_row_extras must
    # hold only the *rest* of the row so the run bundle does not persist the same payload twice per task.
    tasks = discover_gym_tasks(EXAMPLE)
    extras = tasks[0].metadata["gym_row_extras"]
    assert "responses_create_params" not in extras  # not duplicated
    # ...yet materialization still reconstructs the complete source row Gym's verifier needs
    materialize_dataset(tasks, tmp_path / "gym_input.jsonl")
    row = _rows(tmp_path / "gym_input.jsonl")[0]
    source = _rows(EXAMPLE)[0]
    assert {k: v for k, v in row.items() if k != NG_TASK_INDEX} == source


@pytest.mark.asyncio
async def test_a_rollout_carries_an_otlp_trace_the_sdk_can_read(tmp_path: Path) -> None:
    # Gym records a result, not a trace, so the OTLP view is projected from the record. It earns its
    # place only if the SDK's own reader accepts it and finds the agent's answer.
    from nhx_evals_sdk.values.evidence import EVIDENCE_FORMAT_OTLP, EVIDENCE_TRACE
    from nhx_evals_sdk.values.otlp import final_output_text

    dataset = tmp_path / "dataset.jsonl"
    dataset.write_text(json.dumps({"responses_create_params": {"input": "What is 2 + 2?"}}) + "\n", encoding="utf-8")
    tasks = discover_gym_tasks(dataset)
    index_map = materialize_dataset(tasks, tmp_path / "gym_input.jsonl")
    bundle = tmp_path / "rollouts.jsonl"
    bundle.write_text(
        json.dumps(
            {
                NG_TASK_INDEX: 0,
                NG_ROLLOUT_INDEX: 0,
                "reward": 1.0,
                "responses_create_params": {"input": "What is 2 + 2?"},
                "response": {
                    "usage": {"input_tokens": 12, "output_tokens": 3},
                    "output": [
                        {"type": "function_call", "call_id": "c1", "name": "calculator", "arguments": "{}"},
                        {"type": "function_call_output", "call_id": "c1", "output": "4"},
                        {"type": "message", "content": [{"type": "output_text", "text": "The answer is 4."}]},
                    ],
                },
            }
        )
        + "\n",
        encoding="utf-8",
    )

    trial = trials_from_rollouts(bundle, tasks, index_map, run_id="default-run")[0]

    assert trial.evidence is not None
    handle = await trial.evidence.trace(EVIDENCE_TRACE, format=EVIDENCE_FORMAT_OTLP)
    resource_spans = await handle.resource_spans()
    # The agent's answer, not the tool's "4": only AGENT/CHAIN/LLM spans are eligible.
    assert final_output_text(resource_spans) == "The answer is 4."
    kinds = [
        attribute.value.string_value
        for resource_span in resource_spans
        for scope_spans in resource_span.scope_spans
        for span in scope_spans.spans
        for attribute in span.attributes
        if attribute.key == "openinference.span.kind"
    ]
    assert kinds == ["AGENT", "LLM", "TOOL"]


def _fabric_result(*artifacts: dict[str, Any]) -> dict[str, Any]:
    """A Fabric ``RunResult.to_mapping()`` JSON declaring ``artifacts`` (name/kind/path entries)."""
    return {"status": "succeeded", "artifacts": {"artifacts": list(artifacts)}}


def _trial_declaring_fabric_artifacts(tmp_path: Path, artifacts: Sequence[dict[str, Any]]) -> AgentEvalTrial:
    """One completed rollout whose ``fabric_result`` declares ``artifacts``."""
    tasks = discover_gym_tasks(EXAMPLE)
    _ordered, index_map = _index_map(tasks, tmp_path)
    bundle = tmp_path / "rollouts.jsonl"
    bundle.write_text(
        json.dumps(
            {
                NG_TASK_INDEX: 0,
                NG_ROLLOUT_INDEX: 0,
                "reward": 1.0,
                "response": {
                    "usage": {"input_tokens": 4, "output_tokens": 1},
                    "output": [{"type": "message", "content": [{"type": "output_text", "text": _PROJECTED_ANSWER}]}],
                },
                "fabric_result": _fabric_result(*artifacts),
            }
        )
        + "\n",
        encoding="utf-8",
    )
    capture_dir = model_call_capture_dir(tmp_path)
    capture_dir.mkdir(parents=True)
    (capture_dir / "0-0.capture.jsonl").write_text(json.dumps({"model_call_id": "c0"}) + "\n", encoding="utf-8")
    (trial,) = trials_from_rollouts(bundle, tasks, index_map, capture_dir=capture_dir, run_id="default-run")
    return trial


async def _trace_answer(trial: AgentEvalTrial) -> str | None:
    assert trial.evidence is not None
    handle = await trial.evidence.trace(EVIDENCE_TRACE, format=EVIDENCE_FORMAT_OTLP)
    return final_output_text(await handle.resource_spans())


def _declared_warnings(caplog: pytest.LogCaptureFixture) -> list[logging.LogRecord]:
    return [
        record
        for record in caplog.records
        if record.name == _GYM_RESULTS_LOG and record.message.startswith("Declared otlp")
    ]


@pytest.mark.asyncio
async def test_declared_otlp_artifact_supersedes_the_model_call_projection(tmp_path: Path) -> None:
    trace = write_answer_trace(tmp_path, "The declared answer.")

    trial = _trial_declaring_fabric_artifacts(tmp_path, [{"name": "trace", "kind": "otlp", "path": str(trace)}])

    assert await _trace_answer(trial) == "The declared answer."
    assert trial.evidence is not None
    assert EVIDENCE_FORMAT_ATIF not in {descriptor.format for descriptor in trial.evidence.descriptors.values()}


@pytest.mark.asyncio
async def test_declared_otlp_artifact_registers_one_declared_atif_alongside(tmp_path: Path) -> None:
    trace = write_answer_trace(tmp_path, "The declared answer.")
    atif = tmp_path / "relay" / "trajectory-session.atif.json"
    atif.parent.mkdir()
    atif.write_text('{"trajectory": []}\n', encoding="utf-8")

    trial = _trial_declaring_fabric_artifacts(
        tmp_path,
        [
            {"name": "trace", "kind": "otlp", "path": str(trace)},
            {"name": "trajectory", "kind": "atif", "path": str(atif)},
        ],
    )

    assert await _trace_answer(trial) == "The declared answer."
    assert trial.evidence is not None
    assert f"{EVIDENCE_TRACE}:{EVIDENCE_FORMAT_ATIF}" in trial.evidence.descriptors


@pytest.mark.asyncio
async def test_two_declared_atif_artifacts_register_no_atif(tmp_path: Path) -> None:
    trace = write_answer_trace(tmp_path, "The declared answer.")
    atif_a = tmp_path / "relay" / "trajectory-a.atif.json"
    atif_b = tmp_path / "relay" / "trajectory-b.atif.json"
    atif_a.parent.mkdir()
    atif_a.write_text('{"trajectory": []}\n', encoding="utf-8")
    atif_b.write_text('{"trajectory": []}\n', encoding="utf-8")

    trial = _trial_declaring_fabric_artifacts(
        tmp_path,
        [
            {"name": "trace", "kind": "otlp", "path": str(trace)},
            {"name": "trajectory-a", "kind": "atif", "path": str(atif_a)},
            {"name": "trajectory-b", "kind": "atif", "path": str(atif_b)},
        ],
    )

    assert await _trace_answer(trial) == "The declared answer."
    assert trial.evidence is not None
    assert f"{EVIDENCE_TRACE}:{EVIDENCE_FORMAT_ATIF}" not in trial.evidence.descriptors


@pytest.mark.parametrize(
    "artifacts",
    [
        pytest.param([], id="no-fabric-artifacts"),
        pytest.param([{"name": "trajectory", "kind": "atif", "path": "relay/trajectory.atif.json"}], id="atif-alone"),
        pytest.param(
            [
                {"name": "trace-a", "kind": "otlp", "path": "traces/relay-a.jsonl"},
                {"name": "trace-b", "kind": "otlp", "path": "traces/relay-b.jsonl"},
            ],
            id="two-otlp-files",
        ),
        pytest.param([{"name": "trace", "kind": "otlp", "path": "traces/missing.jsonl"}], id="otlp-path-missing"),
    ],
)
@pytest.mark.asyncio
async def test_trials_without_a_single_declared_trace_keep_the_projection(
    tmp_path: Path, artifacts: list[dict[str, Any]], caplog: pytest.LogCaptureFixture
) -> None:
    (tmp_path / "traces").mkdir()
    for name in ("relay-a.jsonl", "relay-b.jsonl"):
        (tmp_path / "traces" / name).write_text('{"resourceSpans": []}\n', encoding="utf-8")
    (tmp_path / "relay").mkdir()
    declared = [{**artifact, "path": str(tmp_path / artifact["path"])} for artifact in artifacts]
    otlp_count = sum(artifact["kind"] == "otlp" for artifact in artifacts)

    with caplog.at_level(logging.WARNING, logger=_GYM_RESULTS_LOG):
        trial = _trial_declaring_fabric_artifacts(tmp_path, declared)

    assert await _trace_answer(trial) == _PROJECTED_ANSWER
    warnings = _declared_warnings(caplog)
    if otlp_count == 0:
        assert warnings == []
    elif otlp_count == 2:
        assert getattr(warnings[-1], "declared_count") == 2
        assert getattr(warnings[-1], "contained_count") == 2
    else:
        assert str(getattr(warnings[-1], "path")).endswith("missing.jsonl")


@pytest.mark.asyncio
async def test_non_mapping_fabric_result_keeps_the_projection(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    tasks = discover_gym_tasks(EXAMPLE)
    _ordered, index_map = _index_map(tasks, tmp_path)
    bundle = tmp_path / "rollouts.jsonl"
    record = {
        NG_TASK_INDEX: 0,
        NG_ROLLOUT_INDEX: 0,
        "reward": 1.0,
        "response": {
            "usage": {"input_tokens": 4, "output_tokens": 1},
            "output": [{"type": "message", "content": [{"type": "output_text", "text": _PROJECTED_ANSWER}]}],
        },
        "fabric_result": "not-a-mapping",
    }
    bundle.write_text(json.dumps(record) + "\n", encoding="utf-8")
    captures = model_call_capture_dir(tmp_path)
    captures.mkdir(parents=True)
    (captures / "0-0.capture.jsonl").write_text(json.dumps({"model_call_id": "c0"}) + "\n", encoding="utf-8")
    with caplog.at_level(logging.WARNING, logger=_GYM_RESULTS_LOG):
        (trial,) = trials_from_rollouts(bundle, tasks, index_map, capture_dir=captures, run_id="default-run")

    assert await _trace_answer(trial) == _PROJECTED_ANSWER
    assert _declared_warnings(caplog) == []


@pytest.mark.asyncio
@pytest.mark.parametrize("escape", ["absolute", "symlink"])
async def test_declared_trace_outside_the_run_directory_keeps_the_projection(
    tmp_path: Path, escape: str, caplog: pytest.LogCaptureFixture
) -> None:
    # Both escapes are readable, non-empty files, so only the containment check can reject them.
    outside = tmp_path.parent / "outside-relay.jsonl"
    outside.write_text('{"resourceSpans": []}\n', encoding="utf-8")
    try:
        if escape == "absolute":
            declared = str(outside)
        else:
            escape_link = tmp_path / "escape.jsonl"
            escape_link.symlink_to(outside)
            declared = str(escape_link)

        with caplog.at_level(logging.WARNING, logger=_GYM_RESULTS_LOG):
            trial = _trial_declaring_fabric_artifacts(tmp_path, [{"name": "trace", "kind": "otlp", "path": declared}])
    finally:
        outside.unlink(missing_ok=True)

    assert await _trace_answer(trial) == _PROJECTED_ANSWER
    warning = _declared_warnings(caplog)[-1]
    assert getattr(warning, "declared_count") == 1
    assert getattr(warning, "contained_count") == 0


@pytest.mark.asyncio
async def test_empty_declared_trace_keeps_the_projection(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    # An empty file means Relay never flushed.
    trace = tmp_path / "traces" / "relay.jsonl"
    trace.parent.mkdir()
    trace.write_text("", encoding="utf-8")

    with caplog.at_level(logging.WARNING, logger=_GYM_RESULTS_LOG):
        trial = _trial_declaring_fabric_artifacts(tmp_path, [{"name": "trace", "kind": "otlp", "path": str(trace)}])

    assert await _trace_answer(trial) == _PROJECTED_ANSWER
    assert getattr(_declared_warnings(caplog)[-1], "path") == str(trace)


def test_success_records_without_rollout_index_get_distinct_ids(tmp_path: Path) -> None:
    # Mirror of the failure-path guard: two successful attempts for one task lacking _ng_rollout_index
    # must not collapse to a single trial id.
    tasks = discover_gym_tasks(EXAMPLE)
    ordered, index_map = _index_map(tasks, tmp_path)
    bundle = tmp_path / "rollouts.jsonl"
    bundle.write_text(
        json.dumps({NG_TASK_INDEX: 0, "reward": 1.0}) + "\n" + json.dumps({NG_TASK_INDEX: 0, "reward": 0.0}) + "\n",
        encoding="utf-8",
    )
    trials = trials_from_rollouts(bundle, tasks, index_map, run_id="default-run")
    assert len(trials) == 2
    assert len({trial.id for trial in trials}) == 2  # distinct ids despite missing rollout index
    assert all(trial.task_id == ordered[0] for trial in trials)


@pytest.mark.asyncio
async def test_indexless_rollouts_of_one_task_get_distinct_trace_ids(tmp_path: Path) -> None:
    # Span identity is derived, and Intake's spans table replaces on it, so two attempts sharing
    # an id would store only the last. Gym does not always record _ng_rollout_index, which leaves
    # the trial id to carry the distinction.
    tasks = discover_gym_tasks(EXAMPLE)
    _, index_map = _index_map(tasks, tmp_path)
    bundle = tmp_path / "rollouts.jsonl"
    bundle.write_text(
        json.dumps({NG_TASK_INDEX: 0, "reward": 1.0, "response": "first"})
        + "\n"
        + json.dumps({NG_TASK_INDEX: 0, "reward": 0.0, "response": "second"})
        + "\n",
        encoding="utf-8",
    )

    trials = trials_from_rollouts(bundle, tasks, index_map, run_id="default-run")

    roots = []
    for trial in trials:
        assert trial.evidence is not None
        spans = await (await trial.evidence.trace("trace", format="otlp")).resource_spans()
        roots.append(spans[0].scope_spans[0].spans[0])

    assert len(roots) == 2
    assert len({root.trace_id for root in roots}) == 2
    assert len({root.span_id for root in roots}) == 2


@pytest.mark.asyncio
async def test_retried_rollout_gets_ids_distinct_from_its_first_attempt(tmp_path: Path) -> None:
    # A retry reuses its task and rollout indices, so only _ng_attempt_index separates it from the
    # attempt it replaced. Without it both land on one trial id — and since trace and span ids are
    # derived from that id, Intake's replace-on-identity would keep only the last attempt's evidence.
    tasks = discover_gym_tasks(EXAMPLE)
    _, index_map = _index_map(tasks, tmp_path)
    bundle = tmp_path / "rollouts.jsonl"
    bundle.write_text(
        json.dumps({NG_TASK_INDEX: 0, NG_ROLLOUT_INDEX: 0, NG_ATTEMPT_INDEX: 0, "reward": 0.0, "response": "first"})
        + "\n"
        + json.dumps({NG_TASK_INDEX: 0, NG_ROLLOUT_INDEX: 0, NG_ATTEMPT_INDEX: 1, "reward": 1.0, "response": "retry"})
        + "\n",
        encoding="utf-8",
    )

    trials = trials_from_rollouts(bundle, tasks, index_map, run_id="default-run")

    assert len(trials) == 2
    assert len({trial.id for trial in trials}) == 2
    # The suffix rule matches _capture_path, so the trial id and the capture key agree on the attempt.
    assert sorted(trial.id for trial in trials) == sorted([f"{trials[0].task_id}:0", f"{trials[0].task_id}:0-a1"])

    roots = []
    for trial in trials:
        assert trial.evidence is not None
        spans = await (await trial.evidence.trace("trace", format="otlp")).resource_spans()
        roots.append(spans[0].scope_spans[0].spans[0])
    assert len({root.trace_id for root in roots}) == 2
    assert len({root.span_id for root in roots}) == 2


async def test_undispatched_rollouts_cannot_lower_pass_at_k_or_satisfy_coverage(tmp_path: Path) -> None:
    from nhx_evals_sdk.agent_eval.evaluator import AgentEvaluator

    tasks, index_map = _two_tasks_and_map(tmp_path)
    bundle = tmp_path / "rollouts.jsonl"
    bundle.write_text(json.dumps({NG_TASK_INDEX: 0, NG_ROLLOUT_INDEX: 0, "response": {}, "reward": 1.0}) + "\n")
    drained = {
        "_ng_failure_class": "cancelled",
        "_ng_dispatch_drained": True,
        "_ng_omitted_rollout": True,
        "_ng_no_persist": True,
    }
    (tmp_path / "rollouts_failures.jsonl").write_text(
        "".join(
            json.dumps({NG_TASK_INDEX: task, NG_ROLLOUT_INDEX: repeat, **drained}) + "\n"
            for task, repeat in [(0, 1), (1, 0), (1, 1)]
        )
    )
    trials = trials_from_rollouts(bundle, tasks, index_map, run_id="run")
    assert [trial.task_id for trial in trials] == [tasks[0].id]
    result = await AgentEvaluator().run(tasks=tasks[:1], trials=trials)
    assert result.summary.score("gym_reward.reward.pass@1").mean == 1.0
    with pytest.raises(RuntimeError, match="no rollout for 1 of 2"):
        require_full_coverage(tasks, covered_task_ids={t.task_id for t in trials}, rollouts_path=bundle)


async def test_explicit_gym_zero_only_counts_the_latest_unsuccessful_attempt(tmp_path: Path) -> None:
    from nhx_evals_sdk.agent_eval.evaluator import AgentEvaluator

    tasks, index_map = _two_tasks_and_map(tmp_path)
    bundle = tmp_path / "rollouts.jsonl"
    bundle.write_text(
        json.dumps({NG_TASK_INDEX: 0, NG_ROLLOUT_INDEX: 0, NG_ATTEMPT_INDEX: 1, "reward": 1.0})
        + "\n"
        + json.dumps({NG_TASK_INDEX: 0, NG_ROLLOUT_INDEX: 1, "reward": 0.0})
        + "\n"
    )
    marked = {"_ng_failure_class": "model_timeout", "_ng_failure_counts_as_zero": True}
    failures = [
        {NG_TASK_INDEX: 0, NG_ROLLOUT_INDEX: 0, **marked},  # successful retry
        {NG_TASK_INDEX: 1, NG_ROLLOUT_INDEX: 0, NG_ATTEMPT_INDEX: 1, **marked},  # counts once
        {NG_TASK_INDEX: 1, NG_ROLLOUT_INDEX: 0, NG_ATTEMPT_INDEX: 0, **marked},
        {NG_TASK_INDEX: 1, NG_ROLLOUT_INDEX: 1, **marked},
        {NG_TASK_INDEX: 1, NG_ROLLOUT_INDEX: 1, NG_ATTEMPT_INDEX: 1, "error": "unavailable"},
        {NG_TASK_INDEX: 1, NG_ROLLOUT_INDEX: 2, "_ng_failure_counts_as_zero": "true"},
        {NG_TASK_INDEX: 1, NG_ROLLOUT_INDEX: 4, **marked},
        {
            NG_TASK_INDEX: 1,
            NG_ROLLOUT_INDEX: 4,
            NG_ATTEMPT_INDEX: 1,
            **marked,
            "_ng_failure_class": "skipped",
            "_ng_omitted": True,
        },
        {NG_TASK_INDEX: 1, NG_ROLLOUT_INDEX: 3, **marked},
        {NG_TASK_INDEX: 1, NG_ROLLOUT_INDEX: 3, NG_ATTEMPT_INDEX: 1, "_ng_omitted_rollout": True},
        {
            NG_TASK_INDEX: 1,
            NG_ROLLOUT_INDEX: 0,
            NG_ATTEMPT_INDEX: 2,
            "_ng_omitted_rollout": True,
            "_ng_dispatch_drained": True,
        },
    ]
    (tmp_path / "rollouts_failures.jsonl").write_text("".join(json.dumps(row) + "\n" for row in failures))
    trials = trials_from_rollouts(bundle, tasks, index_map, run_id="default")
    # The final, undispatched retry leaves the previous attempt's explicit zero intact.
    assert [trial.metadata["reward"] for trial in trials] == [1.0, 0.0] + [None] * (len(failures) - 1)
    result = await AgentEvaluator().run(tasks=tasks, trials=trials)
    scored = {score.trial_id: score.outputs[0].value for score in result.scores if score.outputs}
    assert scored == {trials[0].id: 1.0, trials[1].id: 0.0, trials[3].id: 0.0}
    aggregate = next(score for score in result.summary.scores.scores if score.name == "gym_reward.reward")
    assert aggregate.count == 3
    assert aggregate.mean == pytest.approx(1 / 3)


def test_retry_in_rollouts_does_not_collide_with_its_failed_attempt(tmp_path: Path) -> None:
    # The two loops share an id space: Gym writes the abandoned attempt to the failures sidecar and
    # the retry to rollouts, both under the same task and rollout indices.
    tasks = discover_gym_tasks(EXAMPLE)
    ordered, index_map = _index_map(tasks, tmp_path)
    bundle = tmp_path / "rollouts.jsonl"
    bundle.write_text(
        json.dumps({NG_TASK_INDEX: 0, NG_ROLLOUT_INDEX: 0, NG_ATTEMPT_INDEX: 1, "reward": 1.0}) + "\n",
        encoding="utf-8",
    )
    failures = tmp_path / "rollouts_failures.jsonl"
    failures.write_text(
        json.dumps({NG_TASK_INDEX: 0, NG_ROLLOUT_INDEX: 0, NG_ATTEMPT_INDEX: 0, "error": "boom"}) + "\n",
        encoding="utf-8",
    )

    trials = trials_from_rollouts(bundle, tasks, index_map, run_id="default-run")

    assert len(trials) == 2
    assert len({trial.id for trial in trials}) == 2
    assert all(trial.task_id == ordered[0] for trial in trials)


def test_indexless_failures_get_distinct_trial_ids(tmp_path: Path) -> None:
    # Kill-shaped failures can lack _ng_rollout_index; two for one task must not collapse to one id.
    tasks = discover_gym_tasks(EXAMPLE)
    ordered, index_map = _index_map(tasks, tmp_path)
    bundle = tmp_path / "rollouts.jsonl"
    bundle.write_text("", encoding="utf-8")  # no successes
    failures = tmp_path / "rollouts_failures.jsonl"
    failures.write_text(
        json.dumps({NG_TASK_INDEX: 1, "error": "oom"})
        + "\n"
        + json.dumps({NG_TASK_INDEX: 1, "error": "sigterm"})
        + "\n",
        encoding="utf-8",
    )
    trials = trials_from_rollouts(bundle, tasks, index_map, run_id="default-run")
    assert len(trials) == 2
    assert len({trial.id for trial in trials}) == 2  # distinct ids despite missing rollout index
    assert all(trial.status == AgentEvalTrialStatus.FAILED for trial in trials)
    assert all(trial.task_id == ordered[1] for trial in trials)


def test_malformed_line_in_failures_sidecar_is_skipped(tmp_path: Path) -> None:
    # A truncated line in the abnormal-termination sidecar must not sink the good trials.
    tasks = discover_gym_tasks(EXAMPLE)
    ordered, index_map = _index_map(tasks, tmp_path)
    bundle = tmp_path / "rollouts.jsonl"
    bundle.write_text(json.dumps({NG_TASK_INDEX: 0, NG_ROLLOUT_INDEX: 0, "reward": 1.0}) + "\n", encoding="utf-8")
    failures = tmp_path / "rollouts_failures.jsonl"
    failures.write_text(
        json.dumps({NG_TASK_INDEX: 1, NG_ROLLOUT_INDEX: 0, "error": "boom"}) + "\n{ truncated\n", encoding="utf-8"
    )
    trials = trials_from_rollouts(bundle, tasks, index_map, run_id="default-run")  # must not raise
    statuses = Counter(trial.status for trial in trials)
    assert statuses[AgentEvalTrialStatus.COMPLETED] == 1
    assert statuses[AgentEvalTrialStatus.FAILED] == 1  # the valid failure survived; the bad line was skipped


@pytest.mark.parametrize("value", ["not-a-number", "0.8", True, None, float("inf"), float("nan"), 10**400])
def test_malformed_reward_is_recorded_unscored_not_crashing(tmp_path: Path, value) -> None:
    # A non-numeric reward must not sink the whole batch; the trial is recorded PARTIAL / unscored.
    tasks = discover_gym_tasks(EXAMPLE)
    ordered, index_map = _index_map(tasks, tmp_path)
    bundle = tmp_path / "rollouts.jsonl"
    bundle.write_text(json.dumps({NG_TASK_INDEX: 0, NG_ROLLOUT_INDEX: 0, "reward": value}) + "\n", encoding="utf-8")
    trials = trials_from_rollouts(bundle, tasks, index_map, run_id="default-run")
    assert len(trials) == 1
    assert trials[0].status == AgentEvalTrialStatus.PARTIAL
    assert trials[0].metadata["reward"] is None


def test_a_masked_rollout_is_unscored_with_its_reason(tmp_path: Path) -> None:
    tasks, index_map = _two_tasks_and_map(tmp_path)
    masked = {"mask_sample": True, "failure_kind": "session_lost", "failure_reason": "worker lost"}
    rows = [
        {"reward": 0.0, "reward_components": {"exact": 1.0}, **masked},
        {"reward": 0.0, "reward_components": {"exact": 0.0}, "mask_sample": False},
    ]
    (bundle := tmp_path / "rollouts.jsonl").write_text(
        "".join(json.dumps({NG_TASK_INDEX: i, NG_ROLLOUT_INDEX: 0, **row}) + "\n" for i, row in enumerate(rows))
    )
    trials = trials_from_rollouts(bundle, tasks, index_map, run_id="default")
    assert "reward_components" not in trials[0].metadata
    assert trials[1].metadata["reward_components"] == {"exact": 0.0}
    assert [(trial.status, trial.metadata["reward"], trial.error) for trial in trials] == [
        (AgentEvalTrialStatus.PARTIAL, None, TrialError(type="session_lost", message="worker lost")),
        (AgentEvalTrialStatus.COMPLETED, 0.0, None),
    ]


@pytest.mark.parametrize("failure_kind", [None, "", {"invalid": "kind"}, "session_lost", "agent_run_error"])
def test_masked_rollout_records_available_failure_diagnostics(tmp_path: Path, failure_kind) -> None:
    tasks, index_map = _two_tasks_and_map(tmp_path)
    row = {
        NG_TASK_INDEX: 0,
        NG_ROLLOUT_INDEX: 0,
        "reward": 0.0,
        "mask_sample": True,
        "failure_kind": failure_kind,
        "failure_reason": "sample unusable",
    }
    (bundle := tmp_path / "rollouts.jsonl").write_text(json.dumps(row))
    (trial,) = trials_from_rollouts(bundle, tasks, index_map, run_id="default")
    assert trial.metadata["reward"] is None
    assert trial.status == AgentEvalTrialStatus.PARTIAL
    assert trial.error is not None
    assert trial.error.message == "sample unusable"
    assert trial.error.type == (failure_kind if isinstance(failure_kind, str) and failure_kind else UNKNOWN_ERROR_TYPE)


async def test_masked_reward_uses_native_unscored_metric_path(tmp_path: Path) -> None:
    from nhx_evals_sdk.agent_eval.evaluator import AgentEvaluator

    tasks, _ = _two_tasks_and_map(tmp_path)
    tasks = tasks[:1]
    index_map = {0: tasks[0].id}
    rows = [{"reward": 0.0, "mask_sample": True, "failure_kind": "session_lost"}, {"reward": 1.0}]
    (bundle := tmp_path / "rollouts.jsonl").write_text(
        "".join(json.dumps({NG_TASK_INDEX: 0, NG_ROLLOUT_INDEX: i, **row}) + "\n" for i, row in enumerate(rows))
    )
    trials = trials_from_rollouts(bundle, tasks, index_map, run_id="default")
    result = await AgentEvaluator().run(tasks=tasks, trials=trials)
    by_trial = {score.trial_id: score for score in result.scores}
    assert math.isnan(by_trial[trials[0].id].outputs[0].value)
    assert by_trial[trials[1].id].outputs[0].value == 1.0
    coverage = result.summary.model_dump()["metric_coverage"]["gym_reward"]["reward"]
    assert coverage["failed"] == 0
    scores = {score.name: score for score in result.summary.scores.scores}
    assert scores["gym_reward.reward.pass@1"].mean == 1.0
    assert scores["gym_reward.reward.pass@2"].nan_count == 1
    aggregate = scores["gym_reward.reward"]
    assert (aggregate.count, aggregate.nan_count, aggregate.mean) == (1, 1, 1.0)


def test_trials_from_real_captured_bundle(tmp_path: Path) -> None:
    # End-to-end join against the real mcqa rollout bundle (--limit 2 --num-repeats 2 → 4 records).
    tasks = discover_gym_tasks(EXAMPLE)
    _ordered, index_map = _index_map(tasks, tmp_path)
    trials = trials_from_rollouts(ROLLOUTS, tasks, index_map, run_id="default-run")
    records = _rows(ROLLOUTS)
    assert len(trials) == len(records)  # one trial per rollout record
    assert set(Counter(trial.task_id for trial in trials).values()) == {2}  # 2 attempts per task
    assert all(trial.task_id in {task.id for task in tasks} for trial in trials)
    assert all(trial.metadata["reward"] is not None for trial in trials)  # rewards surfaced


@pytest.mark.asyncio
async def test_pump_stream_writes_file_and_mirrors_to_logger(tmp_path: Path, caplog) -> None:
    # Subprocess output must land on disk in full (the durable record) while the logger mirror lets a
    # caller surface it in their terminal through ordinary logging config. Chunked reads mean a line
    # split across reads must still be emitted once, whole.
    stream = asyncio.StreamReader()
    stream.feed_data(b"first line\nsecond ")
    stream.feed_data(b"line\nno trailing newline")
    stream.feed_eof()
    log_path = tmp_path / "gym_eval.stdout.log"
    tails: dict[str, deque] = {}
    with caplog.at_level(logging.DEBUG, logger="nhx_evals_sdk.agent_eval.runtimes.gym.process"):
        await pump_stream(stream, log_path, label="gym eval", tails=tails, key="stdout")
    assert log_path.read_text(encoding="utf-8") == "first line\nsecond line\nno trailing newline"
    assert list(tails["stdout"]) == ["first line", "second line", "no trailing newline"]
    assert "second line" in caplog.text  # mirrored at DEBUG, not printed unconditionally


@pytest.mark.asyncio
async def test_pump_stream_tail_is_bounded(tmp_path: Path) -> None:
    # The in-memory tail exists only to enrich a failure message; the file is the complete record, so
    # a long collection must not accumulate its whole transcript in memory.
    stream = asyncio.StreamReader()
    stream.feed_data(b"".join(f"line {n}\n".encode() for n in range(LOG_TAIL_LINES * 3)))
    stream.feed_eof()
    tails: dict[str, deque] = {}
    await pump_stream(stream, tmp_path / "out.log", label="gym eval", tails=tails, key="stdout")
    assert len(tails["stdout"]) == LOG_TAIL_LINES
    assert tails["stdout"][-1] == f"line {LOG_TAIL_LINES * 3 - 1}"  # kept the *last* lines
    assert len((tmp_path / "out.log").read_text(encoding="utf-8").splitlines()) == LOG_TAIL_LINES * 3


@pytest.mark.asyncio
async def test_terminate_kills_stalled_component_in_its_own_session() -> None:
    # Like Gym, the supervisor starts a component in a new session with the same stdout pipe.
    proc = await asyncio.create_subprocess_exec(
        sys.executable,
        "-c",
        "import signal, subprocess, time\n"
        "signal.signal(signal.SIGINT, signal.SIG_IGN)\n"
        "subprocess.Popen(['sh', '-c', 'sleep 30 & echo $$; wait'], start_new_session=True)\n"
        "time.sleep(30)\n",
        stdout=asyncio.subprocess.PIPE,
        start_new_session=True,
    )
    assert proc.stdout is not None
    component = int(await asyncio.wait_for(proc.stdout.readline(), timeout=5))
    try:
        await asyncio.wait_for(gym_process.terminate(proc, grace_s=0.1), timeout=3)
        assert await asyncio.wait_for(proc.stdout.read(), timeout=1) == b""
    finally:
        with suppress(ProcessLookupError):
            os.killpg(component, signal.SIGKILL)
        if proc.returncode is None:
            proc.kill()
        await proc.wait()


@pytest.mark.asyncio
async def test_terminate_still_interrupts_gym_when_process_inspection_is_denied(monkeypatch, caplog) -> None:
    # A sandboxed macOS host denies psutil's PID scan with a plain PermissionError, not AccessDenied.
    class DeniedProcess:
        def __init__(self, pid: int) -> None:
            self.pid = pid

        def children(self) -> list[Any]:
            raise PermissionError(1, "Operation not permitted")

    denied = SimpleNamespace(
        Process=DeniedProcess, NoSuchProcess=psutil.NoSuchProcess, Error=psutil.Error, pid_exists=psutil.pid_exists
    )
    monkeypatch.setattr(gym_process, "psutil", denied)
    proc = await asyncio.create_subprocess_exec(
        sys.executable, "-c", "import time; time.sleep(30)", start_new_session=True
    )
    try:
        with caplog.at_level(logging.WARNING):
            await asyncio.wait_for(gym_process.terminate(proc, grace_s=5), timeout=10)
        assert proc.returncode is not None
        assert "Cannot inspect Gym component groups" in caplog.text
    finally:
        if proc.returncode is None:
            proc.kill()
        await proc.wait()


@pytest.mark.asyncio
async def test_terminate_returns_when_an_uninspected_component_holds_stdout(monkeypatch) -> None:
    # The uninspected component runs in its own session and inherits the supervisor's stdout.
    monkeypatch.setattr(gym_process, "_component_groups", lambda pid: [])
    monkeypatch.setattr(gym_process, "KILL_WAIT_S", 0.2)
    proc = await asyncio.create_subprocess_exec(
        sys.executable,
        "-c",
        "import signal, subprocess, time\n"
        "signal.signal(signal.SIGINT, signal.SIG_IGN)\n"
        "subprocess.Popen(['sh', '-c', 'sleep 30 & echo $$; wait'], start_new_session=True)\n"
        "time.sleep(30)\n",
        stdout=asyncio.subprocess.PIPE,
        start_new_session=True,
    )
    assert proc.stdout is not None
    component = int(await asyncio.wait_for(proc.stdout.readline(), timeout=5))
    try:
        await asyncio.wait_for(gym_process.terminate(proc, grace_s=0.1), timeout=3)
        assert proc.returncode == -signal.SIGKILL
        # Whether wait() also waits for EOF depends on the Python patch version.
        with pytest.raises(asyncio.TimeoutError):
            await asyncio.wait_for(proc.stdout.read(1), timeout=0.1)
    finally:
        with suppress(ProcessLookupError):
            os.killpg(component, signal.SIGKILL)
        if proc.returncode is None:
            proc.kill()
        await asyncio.wait_for(proc.communicate(), timeout=5)


@pytest.mark.asyncio
async def test_terminate_warns_when_wait_stalls_after_sigkill(monkeypatch, caplog) -> None:
    # Model older asyncio versions where a pipe held by a grandchild can keep wait() pending.
    async def stuck_wait() -> int:
        return await asyncio.Future()

    proc = Mock(spec=asyncio.subprocess.Process, pid=123, returncode=None, wait=stuck_wait)
    signals = []
    monkeypatch.setattr(gym_process, "os", SimpleNamespace(getpgid=lambda pid: pid))
    monkeypatch.setattr(gym_process, "_component_groups", lambda pid: [])
    monkeypatch.setattr(gym_process, "_signal_group", lambda pgid, sig: signals.append(sig))
    monkeypatch.setattr(gym_process, "KILL_WAIT_S", 0.01)

    with caplog.at_level(logging.WARNING):
        await asyncio.wait_for(gym_process.terminate(proc, grace_s=0.01), timeout=3)
    assert signals == [signal.SIGINT, signal.SIGKILL]
    assert "output pipe is still held open" in caplog.text


@pytest.mark.asyncio
async def test_drain_pumps_returns_when_pipe_never_reaches_eof(tmp_path: Path, caplog) -> None:
    # A pump ends only at pipe EOF, which needs every inheritor of the write end to close it. Ray
    # daemonizes gcs_server outside our process group (see terminate), so a survivor can hold the fd
    # open forever. Draining must therefore be bounded: teardown cannot block on a leaked grandchild.
    stream = asyncio.StreamReader()
    stream.feed_data(b"partial output\n")  # data, but deliberately no feed_eof()
    pump = asyncio.create_task(pump_stream(stream, tmp_path / "stuck.log", label="gym env start"))
    await asyncio.sleep(0)  # let the pump consume what's buffered and block on the next read

    with caplog.at_level(logging.WARNING):
        await asyncio.wait_for(drain_pumps([pump], grace_s=0.05, what="gym env start"), timeout=5)

    assert pump.cancelled() or pump.done()  # abandoned, not awaited forever
    assert "did not finish" in caplog.text  # and the truncation is reported, not silent
    # whatever was read before the stall is still on disk — the file is not lost
    assert "partial output" in (tmp_path / "stuck.log").read_text(encoding="utf-8")


@pytest.mark.asyncio
async def test_drain_pumps_awaits_normal_completion(tmp_path: Path, caplog) -> None:
    # The bounded drain must not truncate the common case: a pump that reaches EOF is awaited to
    # completion and produces no warning.
    stream = asyncio.StreamReader()
    stream.feed_data(b"all of it\n")
    stream.feed_eof()
    tails: dict[str, deque] = {}
    pump = asyncio.create_task(pump_stream(stream, tmp_path / "done.log", label="gym eval", tails=tails))
    with caplog.at_level(logging.WARNING):
        await drain_pumps([pump], grace_s=5, what="gym eval")
    assert pump.done() and not pump.cancelled()
    assert list(tails["stdout"]) == ["all of it"]
    assert "did not finish" not in caplog.text


def test_trials_reject_index_map_disagreeing_with_tasks(tmp_path: Path) -> None:
    # Defence in depth: the index map and the task list must describe the same run. If they diverge,
    # trials would be attributed to tasks the caller never asked to score. People make optimization
    # decisions from these numbers, so a disagreement is a hard error, never a best-effort join.
    tasks = discover_gym_tasks(EXAMPLE)
    _ordered, index_map = _index_map(tasks, tmp_path)
    bundle = tmp_path / "rollouts.jsonl"
    bundle.write_text(json.dumps({NG_TASK_INDEX: 0, NG_ROLLOUT_INDEX: 0, "reward": 1.0}) + "\n", encoding="utf-8")
    with pytest.raises(ValueError, match="does not match"):
        trials_from_rollouts(bundle, tasks[1:], index_map, run_id="default-run")  # map covers a task not in the list


def test_success_record_without_usable_index_is_counted_not_silently_dropped(tmp_path: Path, caplog) -> None:
    # A success record with no usable _ng_task_index can't be attributed, but dropping it silently is
    # the dangerous case: with num_repeats > 1 the task keeps its other trials, so require_full_coverage
    # won't fire and the task is simply scored on fewer attempts than were actually run. Count + warn,
    # matching what the failures loop already does.
    tasks = discover_gym_tasks(EXAMPLE)
    _ordered, index_map = _index_map(tasks, tmp_path)
    bundle = tmp_path / "rollouts.jsonl"
    bundle.write_text(
        json.dumps({NG_TASK_INDEX: 0, NG_ROLLOUT_INDEX: 0, "reward": 1.0})
        + "\n"
        + json.dumps({NG_ROLLOUT_INDEX: 1, "reward": 0.0})  # no _ng_task_index at all
        + "\n",
        encoding="utf-8",
    )
    with caplog.at_level(logging.WARNING):
        trials = trials_from_rollouts(bundle, tasks, index_map, run_id="default-run")
    assert len(trials) == 1  # the unattributable record is still skipped
    assert "1 Gym rollout record(s)" in caplog.text  # ...but reported, with the count
    assert NG_TASK_INDEX in caplog.text
    assert str(bundle) in caplog.text


def test_odd_sidecar_index_is_counted_not_fatal(tmp_path: Path) -> None:
    # The failures sidecar is read tolerantly on purpose: it is written during abnormal termination,
    # so one odd record must not discard every already-parsed success. An unknown index there is
    # unattributable, not evidence of a bad join — and it cannot inflate a score, since failures carry
    # no reward and any task left with no trial still trips require_full_coverage.
    tasks = discover_gym_tasks(EXAMPLE)
    _ordered, index_map = _index_map(tasks, tmp_path)
    bundle = tmp_path / "rollouts.jsonl"
    bundle.write_text(json.dumps({NG_TASK_INDEX: 0, NG_ROLLOUT_INDEX: 0, "reward": 1.0}) + "\n", encoding="utf-8")
    failures = tmp_path / "rollouts_failures.jsonl"
    failures.write_text(json.dumps({NG_TASK_INDEX: 999, "error": "boom"}) + "\n", encoding="utf-8")

    trials = trials_from_rollouts(bundle, tasks, index_map, run_id="default-run")  # must not raise
    assert len(trials) == 1  # the good success survived
    assert trials[0].task_id == tasks[0].id


def test_odd_success_index_still_raises(tmp_path: Path) -> None:
    # The mirror of the above: in the *successes* file an unknown index means Gym reindexed the
    # dataset, so every reward attribution is suspect. That must stay fatal.
    tasks = discover_gym_tasks(EXAMPLE)
    _ordered, index_map = _index_map(tasks, tmp_path)
    bundle = tmp_path / "rollouts.jsonl"
    bundle.write_text(json.dumps({NG_TASK_INDEX: 999, NG_ROLLOUT_INDEX: 0, "reward": 1.0}) + "\n", encoding="utf-8")
    with pytest.raises(ValueError, match="not one of"):
        trials_from_rollouts(bundle, tasks, index_map, run_id="default-run")


def test_incomplete_collection_raises_with_pointers_to_the_evidence(tmp_path: Path) -> None:
    # AgentEvaluator already hard-fails on a task with no trial (evaluator._score_trials), deliberately:
    # an incomplete run must not read as a successful one with lower counts. Synthesizing FAILED trials
    # here would defeat that guard *and* skew the mean, since an unscored trial is excluded from it.
    # So keep failing — but fail from the runner, naming the evidence, instead of leaving the operator
    # with the evaluator's bare task-id list after paying the full collection cost.
    tasks = discover_gym_tasks(EXAMPLE)
    rollouts = tmp_path / "rollouts.jsonl"
    covered = [trial_task_id for trial_task_id in [tasks[0].id]]
    with pytest.raises(RuntimeError) as excinfo:
        require_full_coverage(tasks, covered_task_ids=set(covered), rollouts_path=rollouts)
    message = str(excinfo.value)
    assert str(rollouts) in message  # points at the bundle
    assert "rollouts_failures.jsonl" in message  # ...and the sidecar
    assert str(tmp_path) in message  # ...and the work dir holding gym_env.log / gym_eval.*.log
    assert str(len(tasks) - 1) in message  # says how many tasks went unrepresented


def test_full_coverage_passes_silently(tmp_path: Path) -> None:
    tasks = discover_gym_tasks(EXAMPLE)
    require_full_coverage(tasks, covered_task_ids={t.id for t in tasks}, rollouts_path=tmp_path / "rollouts.jsonl")


def test_reward_metric_shape() -> None:
    metric = GymRewardMetric()
    assert metric.type == "gym_reward"
    assert len(metric.output_spec()) == 1


@pytest.mark.asyncio
async def test_reward_metric_missing_reward_is_unscored_not_zero() -> None:
    metric = GymRewardMetric()
    scored = await metric.compute_scores(
        MetricInput(row=DatasetRow(data={}), candidate=CandidateOutput(metadata={"reward": 1.0}))
    )
    assert scored.outputs[0].value == 1.0
    # A missing reward must be unscored (NaN, excluded from the mean), not a spurious 0.0.
    unscored = await metric.compute_scores(MetricInput(row=DatasetRow(data={}), candidate=CandidateOutput(metadata={})))
    assert math.isnan(unscored.outputs[0].value)


def test_real_fixture_carries_the_schema_the_runner_reads() -> None:
    # Contract guard: the captured mcqa rollout bundle has the fields the runner depends on.
    records = _rows(ROLLOUTS)
    assert records
    for record in records:
        for key in ("responses_create_params", "response", "reward", "_ng_task_index", "_ng_rollout_index"):
            assert key in record, key


def test_aggregate_metrics_sidecar_with_invalid_utf8_is_skipped_not_raised(tmp_path: Path) -> None:
    # UnicodeDecodeError is a ValueError, not an OSError, so it slipped past the parse handler and would
    # raise straight out of run_tasks -- discarding every trial from a collection that already succeeded.
    rollouts_path = tmp_path / "rollouts.jsonl"
    _aggregate_metrics_path_for(rollouts_path).write_bytes(b'[{"agent_ref": {"name": "a"}, "x": \xff}]')

    assert read_run_aggregations(rollouts_path) is None


# ---------------------------------------------------------------------------
# Config pre-flight: override serialization, selection args, `gym env validate`
# ---------------------------------------------------------------------------


def test_hydra_scalars_use_hydra_spellings_not_python_ones() -> None:
    # `str(None)` is "None" and `str(True)` is "True" — both of which Hydra reads back as *strings*,
    # silently setting the literal text instead of a null or a boolean.
    assert hydra_scalar(None) == "null"
    assert hydra_scalar(True) == "true"
    assert hydra_scalar(False) == "false"
    assert hydra_scalar([1, None]) == "[1,null]"
    assert hydra_scalar(0.7) == "0.7"


def test_hydra_strings_are_quoted_so_the_grammar_cannot_retype_them() -> None:
    # Hydra's grammar is typed: unquoted, "true" parses as a bool, "null" as None, "1.5" as a float,
    # and "a,b" as a *sweep* — so a string override would silently become something else.
    assert hydra_scalar("true") == "'true'"
    assert hydra_scalar("null") == "'null'"
    assert hydra_scalar("1.5") == "'1.5'"
    assert hydra_scalar("a,b") == "'a,b'"
    assert hydra_scalar("A[B") == "'A[B'"  # unquoted this does not parse at all
    assert hydra_scalar("") == "''"
    # Only the quote is escaped: Hydra does not decode `\\` inside a quoted value, so escaping
    # backslashes would double them.
    assert hydra_scalar("he'llo") == "'he\\'llo'"
    assert hydra_scalar("back\\slash") == "'back\\slash'"
    # Interpolation survives quoting — the override sets the text, OmegaConf resolves it on read.
    assert hydra_scalar("${policy_base_url}") == "'${policy_base_url}'"


def test_hydra_rejects_a_value_it_cannot_express() -> None:
    # A trailing backslash escapes the closing quote and leaves the value unterminated; there is no
    # spelling that avoids it, so say so rather than emit something unparseable.
    with pytest.raises(ValueError, match="ends with a backslash"):
        hydra_scalar("ends\\")


def test_hydra_dicts_nested_in_a_list_use_the_grammars_bare_keys() -> None:
    # A mapping reached through a list has no dotted path to flatten onto, so it has to be spelled
    # inline. `str()` would emit Python's repr — `{'b': 1}` — whose quoted keys Hydra's `dictKey`
    # rule has no form for and rejects outright.
    assert hydra_scalar({"b": 1}) == "{b:1}"
    assert hydra_scalar([{"b": 1}, {"c": "true"}]) == "[{b:1},{c:'true'}]"
    # The typed spellings hold at depth: values recurse through the same function.
    assert hydra_scalar({"b": None, "c": True, "d": "a,b"}) == "{b:null,c:true,d:'a,b'}"
    assert hydra_scalar({"b": {"c": [1, "x"]}}) == "{b:{c:[1,'x']}}"
    assert hydra_scalar({}) == "{}"


@pytest.mark.parametrize("key", ["true", "NULL", "1.5", "inf", "b:c", "b,c", "b}c", "b'c", "", 1])
def test_hydra_rejects_dict_keys_it_would_retype_or_fail_to_parse(key: object) -> None:
    # Keys are emitted bare because the grammar has no quoted form, which leaves them at the mercy
    # of the lexer: `{true:1}` keys on the boolean True and `{b:c:1}` does not parse. Neither is what
    # the caller wrote, and the second is not even loud, so refuse both.
    with pytest.raises(ValueError, match="dict key"):
        hydra_scalar([{key: 1}])


def test_flatten_overrides_produces_forcing_dotted_paths() -> None:
    flattened = _flatten_overrides({"a": {"b": {"c": 1}}, "d": "x"})
    # `++` not `+`: a bare `+` fails on a key the merged config already defines, which is precisely
    # the case an override exists for.
    assert flattened == ["++a.b.c=1", "++d='x'"]
    assert _flatten_overrides({}) == []


def test_flatten_overrides_keeps_an_empty_mapping_instead_of_dropping_it() -> None:
    # An empty mapping has no leaves to descend to, so recursing emits nothing and the override
    # vanishes — the caller asked to clear `a` and the run would silently keep the config's value.
    assert _flatten_overrides({"a": {}}) == ["++a={}"]


def test_flatten_overrides_serializes_a_list_of_dicts() -> None:
    assert _flatten_overrides({"a": {"b": [{"c": 1}]}}) == ["++a.b=[{c:1}]"]


def _config(**kwargs: Any) -> GymRuntimeConfig:
    return GymRuntimeConfig(agent="simple_agent", agent_config="cfg.yaml", resources_server="mcqa", **kwargs)


@pytest.mark.parametrize(
    ("key", "value"), [("count_failure_classes_as_zero", ["agent_error"]), ("count_missing_rollouts_as_zero", True)]
)
def test_rejects_aggregate_only_scoring_options(key, value) -> None:
    with pytest.raises(ValueError, match=key):
        _config(hydra_params={key: value})


def test_allows_disabled_aggregate_options() -> None:
    params = {"count_failure_classes_as_zero": [], "count_missing_rollouts_as_zero": False}
    assert _config(hydra_params=params).hydra_params == params


def test_selection_without_resources_server(tmp_path: Path) -> None:
    config = GymRuntimeConfig(agent="self_scoring", agent_config="self_scoring.yaml")
    args = selection_args(config, tmp_path)
    assert "--resources-server" not in args
    assert not any(".resources_server." in arg for arg in args)


def test_legacy_empty_resources_server_is_equivalent_to_omission(tmp_path: Path) -> None:
    config = GymRuntimeConfig(
        agent="self_scoring", agent_config="cfg.yaml", resources_server="", bind_resources_server=False
    )
    assert config.resources_server is None
    omitted = GymRuntimeConfig(agent="self_scoring", agent_config="cfg.yaml", bind_resources_server=False)
    assert selection_args(config, tmp_path) == selection_args(omitted, tmp_path)


def test_selection_binds_the_resources_server_by_default(tmp_path: Path) -> None:
    selection = selection_args(_config(), tmp_path)
    assert "--resources-server" in selection and "mcqa" in selection
    assert "+simple_agent.responses_api_agents.simple_agent.resources_server.type=resources_servers" in selection
    assert "+simple_agent.responses_api_agents.simple_agent.resources_server.name=mcqa" in selection


def test_selection_omits_the_binding_when_the_caller_binds_it_themselves(tmp_path: Path) -> None:
    # gdpval registers its server as `gdpval_resources_server`, so the automatic binding is wrong for
    # it and the caller supplies their own. Emitting both would leave the config ambiguous.
    selection = selection_args(
        _config(
            bind_resources_server=False,
            hydra_params={
                "simple_agent": {"responses_api_agents": {"simple_agent": {"resources_server": {"name": "other"}}}}
            },
        ),
        tmp_path,
    )
    assert not [arg for arg in selection if arg.startswith("+simple_agent.")]
    assert "++simple_agent.responses_api_agents.simple_agent.resources_server.name='other'" in selection


@pytest.mark.parametrize(
    "awkward",
    [
        pytest.param("run with spaces", id="spaces"),
        pytest.param("run,with,commas", id="commas"),
        pytest.param("run[1]", id="brackets"),
    ],
)
def test_selection_quotes_a_work_dir_containing_hydra_grammar(tmp_path: Path, awkward: str) -> None:
    # Raised by review on #1295. `hydra.run.dir` is a path, and Hydra's grammar reads `,` as a sweep
    # separator and `[` as a list opener. Checked against Hydra's own parser: unquoted, `/tmp/a,b`
    # comes back as a ChoiceSweep and `/tmp/x[1]` raises OverrideParseException. Quoting round-trips
    # all three, so the value has to go through hydra_scalar like every other override.
    work_dir = tmp_path / awkward
    arg = next(a for a in selection_args(_config(), work_dir) if a.startswith("hydra.run.dir="))
    value = arg.removeprefix("hydra.run.dir=")
    assert value == hydra_scalar(str(work_dir / "gym_hydra"))
    assert value.startswith("'") and value.endswith("'")


def test_selection_redirects_hydra_output_under_the_run_work_dir(tmp_path: Path) -> None:
    # Gym writes `outputs/<date>/<time>/` relative to cwd, and the subprocesses inherit ours so Gym
    # can find env.yaml — so without this every run litters the caller's directory.
    selection = selection_args(_config(), tmp_path)
    assert f"hydra.run.dir={hydra_scalar(str(tmp_path / 'gym_hydra'))}" in selection


def _stub_gym(tmp_path: Path, *, exit_code: int, message: str) -> str:
    """A stand-in for the `gym` CLI that records its argv and exits how the test wants."""
    script = tmp_path / "stub-gym"
    script.write_text(
        "#!/usr/bin/env python3\n"
        "import pathlib, sys\n"
        f"pathlib.Path({str(tmp_path / 'argv.txt')!r}).write_text('\\n'.join(sys.argv[1:]))\n"
        f"print({message!r})\n"
        f"sys.exit({exit_code})\n",
        encoding="utf-8",
    )
    script.chmod(0o755)
    return str(script)


@pytest.mark.asyncio
async def test_validate_config_passes_the_selection_and_logs_the_report(tmp_path: Path) -> None:
    runner = GymAgentTaskRunner(config=_config())
    gym = _stub_gym(tmp_path, exit_code=0, message="Config is valid.")

    await runner._validate_config(gym, ["--resources-server", "mcqa"], {}, tmp_path)

    assert (tmp_path / "argv.txt").read_text().splitlines() == ["env", "validate", "--resources-server", "mcqa"]
    # Kept next to the run's other logs so a passing pre-flight is still auditable afterwards.
    assert (tmp_path / "gym_validate.log").read_text().strip() == "Config is valid."


@pytest.mark.asyncio
async def test_validate_config_raises_with_gyms_own_report(tmp_path: Path) -> None:
    # The whole point of the pre-flight: surface Gym's diagnosis before a Ray cluster and several
    # uvicorn servers start, rather than as a readiness timeout that says nothing about the cause.
    complaint = "Error: references resources_servers/'gdpval', which is not defined"
    runner = GymAgentTaskRunner(config=_config())
    gym = _stub_gym(tmp_path, exit_code=1, message=complaint)

    with pytest.raises(RuntimeError) as excinfo:
        await runner._validate_config(gym, [], {}, tmp_path)

    assert complaint in str(excinfo.value)
    assert "mcqa" in str(excinfo.value)


def test_invocation_env_inherits_the_process_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    # Gym honours ordinary variables a caller expects to carry over — proxies, HF_TOKEN — so the
    # parent environment is the base layer rather than being replaced.
    monkeypatch.setenv("A485_INHERITED", "from-parent")
    assert gym_invocation_env(_config())["A485_INHERITED"] == "from-parent"


def test_invocation_env_disables_rays_uv_hook_by_default() -> None:
    # Gym launches each server from its own subdir with its own .venv; Ray's uv-project replication
    # asserts the driver's cwd holds the pyproject and aborts startup.
    assert gym_invocation_env(_config())["RAY_ENABLE_UV_RUN_RUNTIME_ENV"] == "0"


def test_env_vars_win_over_the_inherited_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    # The point of the field: naming a variable in the run config makes it a property of the
    # environment being run, not of whoever launched the runner.
    monkeypatch.setenv("WMT_TRANSLATION_COMET_PY_CACHE", "/whatever-the-launcher-had")
    env = gym_invocation_env(_config(env_vars={"WMT_TRANSLATION_COMET_PY_CACHE": "/from-the-run-config"}))
    assert env["WMT_TRANSLATION_COMET_PY_CACHE"] == "/from-the-run-config"


def test_env_vars_can_restore_rays_uv_hook() -> None:
    # The Ray default exists to make Gym work, not as an invariant — someone debugging that hook
    # needs a way to put it back, so an explicit value has to outrank it.
    env = gym_invocation_env(_config(env_vars={"RAY_ENABLE_UV_RUN_RUNTIME_ENV": "1"}))
    assert env["RAY_ENABLE_UV_RUN_RUNTIME_ENV"] == "1"


def _gym_with_packages(root: Path, *packages: str) -> str:
    """Create a fake Gym install under ``root`` and return the path of its ``gym`` command.

    It has the three things ``is_gym_0_7`` looks at:

    - ``site/nemo_gym``: a Gym package holding ``cli`` and each of ``packages``. Pass ``"rollouts"`` for the Gym
      after 0.7, or nothing for 0.7.
    - ``venv/bin/python``: a script that starts this test's Python with ``site`` on its import path, then runs the
      file it is given.
    - ``gym``: the returned path, a symlink to ``venv/bin/gym``, as a tool installer creates.
    """
    gym_package = root / "site" / "nemo_gym"
    for package in ("cli", *packages):
        (gym_package / package).mkdir(parents=True)
    # Found, never imported: Gym's own import is slow and has side effects.
    (gym_package / "__init__.py").write_text("raise RuntimeError('imported')\n")
    bin_dir = root / "venv" / "bin"
    bin_dir.mkdir(parents=True)
    python = bin_dir / "python"
    code = (
        f"import runpy, sys; sys.path.append({str(gym_package.parent)!r}); "
        "runpy.run_path(sys.argv[1], run_name='__main__')"
    )
    # Called as `python -P <file>`, so $2 is the file.
    python.write_text(f'#!/bin/sh\nexec {shlex.quote(sys.executable)} -P -c {shlex.quote(code)} "$2"\n')
    python.chmod(0o755)
    (bin_dir / "gym").write_text("")
    link = root / "gym"
    link.symlink_to(bin_dir / "gym")
    return str(link)


@pytest.mark.parametrize(("packages", "expected"), [((), True), (("rollouts",), False)])
def test_gym_0_7_is_told_from_the_next_gym_by_its_files(
    tmp_path: Path, packages: tuple[str, ...], expected: bool, caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level(logging.WARNING):
        assert is_gym_0_7(_gym_with_packages(tmp_path, *packages), {}) is expected

    # A failed check is also False, but it warns.
    assert "Could not tell which Gym" not in caplog.text


@pytest.mark.parametrize(("installed", "supplied"), [((), ("rollouts",)), (("rollouts",), ())])
def test_the_gym_that_pythonpath_supplies_decides_whether_it_is_0_7(
    tmp_path: Path, installed: tuple[str, ...], supplied: tuple[str, ...], caplog: pytest.LogCaptureFixture
) -> None:
    gym = _gym_with_packages(tmp_path / "installed", *installed)
    _gym_with_packages(tmp_path / "supplied", *supplied)

    with caplog.at_level(logging.WARNING):
        assert is_gym_0_7(gym, {"PYTHONPATH": str(tmp_path / "supplied" / "site")}) is (supplied == ())

    assert "Could not tell which Gym" not in caplog.text


def test_a_gym_that_cannot_be_inspected_keeps_the_current_rules_and_says_so(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level(logging.WARNING):
        assert is_gym_0_7(str(tmp_path / "gym"), {}) is False

    assert "Could not tell which Gym" in caplog.text


def test_a_failed_version_check_is_not_read_as_an_answer(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    gym = _gym_with_packages(tmp_path)
    shutil.rmtree(tmp_path / "site")

    with caplog.at_level(logging.WARNING):
        assert is_gym_0_7(gym, {}) is False

    assert "Could not tell which Gym" in caplog.text


@pytest.mark.parametrize(
    ("value", "current", "gym_0_7"),
    [
        (0.5, 0.5, 0.5),
        (True, None, 1.0),
        ("0.8", None, 0.8),
        ("high", None, None),
        (None, None, None),
        ([1], None, None),
        (float("nan"), None, None),
        ("inf", None, None),
    ],
)
def test_only_gym_0_7_rewards_are_read_from_strings_and_booleans(
    value: Any, current: float | None, gym_0_7: float | None
) -> None:
    record = {"response": {}, "reward": value}

    assert selected_reward(record, "reward") == current
    assert selected_reward({**record, GYM_0_7_KEY: True}, "reward") == gym_0_7


@pytest.mark.parametrize(("gym_0_7", "scored"), [(True, True), (False, False)])
def test_trials_read_rewards_by_the_gym_that_wrote_them(tmp_path: Path, gym_0_7: bool, scored: bool) -> None:
    tasks, index_map = _two_tasks_and_map(tmp_path)
    rollouts = tmp_path / "rollouts.jsonl"
    line = json.dumps({NG_TASK_INDEX: 0, NG_ROLLOUT_INDEX: 0, "response": {}, "reward": True}) + "\n"
    rollouts.write_text(line)

    (trial,) = trials_from_rollouts(rollouts, tasks, index_map, run_id="run", gym_0_7=gym_0_7)

    assert (trial.status is AgentEvalTrialStatus.COMPLETED) is scored
    # The mark is for reading only; Gym's file stays as Gym wrote it.
    assert rollouts.read_text() == line


@pytest.mark.parametrize(
    ("gym_0_7", "hydra_params", "output", "added"),
    [
        (True, {}, "", True),
        (True, {"dispatch_budget_s": 60}, "", False),
        # A budget from a Gym config file shows only in what Gym prints.
        (True, {}, "Dispatch budget: 1 min. New rollouts stop being dispatched with under 1 min left.", False),
        (False, {}, "", False),
    ],
)
async def test_an_attempt_that_gym_0_7_did_not_record_is_a_failed_trial(
    tmp_path: Path, gym_0_7: bool, hydra_params: dict[str, Any], output: str, added: bool
) -> None:
    tasks, index_map = _two_tasks_and_map(tmp_path)
    rollouts = tmp_path / "rollouts.jsonl"
    attempts = [{NG_TASK_INDEX: task, NG_ROLLOUT_INDEX: rollout} for task in (0, 1) for rollout in (0, 1)]
    written = {
        "rollouts_materialized_inputs": attempts,
        "rollouts": [{**attempts[0], "response": {}, "reward": 1.0}, {**attempts[2], "response": {}, "reward": 0.5}],
        "rollouts_failures": [{**attempts[1], "_ng_failure_class": "agent_run_error"}],
    }
    for name, rows in written.items():
        (tmp_path / f"{name}.jsonl").write_text("".join(f"{json.dumps(row)}\n" for row in rows))
    gym = tmp_path / "gym"
    gym.write_text(f"#!/bin/sh\necho {shlex.quote(output)}\n")
    gym.chmod(0o755)
    progress = AsyncMock()
    runner = GymAgentTaskRunner(config=_config(hydra_params=hydra_params), progress=progress)
    runner._gym_0_7 = gym_0_7

    await runner._collect_rollouts(str(gym), [], tmp_path / "gym_input.jsonl", rollouts, tmp_path, {})

    trials = trials_from_rollouts(rollouts, tasks, index_map, run_id="run", gym_0_7=gym_0_7)
    assert [trial.metadata["reward"] for trial in trials] == [1.0, 0.5, None] + [None] * added
    types = [trial.error.type for trial in trials if trial.error is not None]
    assert types == ["agent_run_error"] + ["not_recorded"] * added
    # The live counts see it too, so they agree with the results.
    assert sum(len(call.args[0]) for call in progress.finished.await_args_list) == len(trials)


def test_the_gym_0_7_mark_matches_the_sandboxed_hosts() -> None:
    host = Path(__file__).parents[3] / "sandboxed_gym/src/sandboxed_gym/runtime/gym_host_runtime.py"

    assert f'GYM_0_7_RESULT_KEY = "{GYM_0_7_KEY}"' in host.read_text(encoding="utf-8")


def test_gym_executable_reports_how_to_install_when_absent(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(gym_process, "which", lambda _: None)
    with pytest.raises(RuntimeError, match="own environment"):
        gym_executable()


def _gym_environment(root: Path, direct_url: str | None) -> Path:
    """An environment with NeMo Gym installed, and ``direct_url`` as the installer's record of where it came from."""
    gym = root / "bin" / "gym"
    gym.parent.mkdir(parents=True)
    gym.touch()
    package = root / "lib" / "python3.13" / "site-packages" / "nemo_gym-0.7.1.dist-info"
    package.mkdir(parents=True)
    (package / "METADATA").write_text("Metadata-Version: 2.1\nName: nemo-gym\nVersion: 0.7.1\n")
    if direct_url is not None:
        (package / "direct_url.json").write_text(direct_url)
    return gym


def _git_install(revision: str) -> str:
    url = "https://github.com/NVIDIA-NeMo/Gym.git"
    return json.dumps({"url": url, "vcs_info": {"vcs": "git", "requested_revision": "v0.7.1", "commit_id": revision}})


@pytest.mark.parametrize(
    ("direct_url", "revision"),
    [
        (_git_install("a" * 40), "a" * 40),
        (None, None),
        (json.dumps({"url": "file:///src/Gym", "dir_info": {"editable": True}}), None),
        ("not json", None),
    ],
    ids=["git", "pypi", "editable", "unreadable"],
)
def test_the_installed_gym_commit_is_read_from_the_executables_own_environment(
    tmp_path: Path, direct_url: str | None, revision: str | None
) -> None:
    gym = _gym_environment(tmp_path / "tools" / "nemo-gym", direct_url)
    # A tool installer puts a symlink on PATH, not the environment itself.
    on_path = tmp_path / "bin" / "gym"
    on_path.parent.mkdir()
    on_path.symlink_to(gym)

    assert installed_gym_revision(str(on_path), {}) == revision


def test_a_gym_outside_any_environment_reports_no_commit(tmp_path: Path) -> None:
    assert installed_gym_revision(str(tmp_path / "bin" / "gym"), {}) is None


def test_no_commit_is_reported_when_pythonpath_supplies_another_gym(tmp_path: Path) -> None:
    gym = str(_gym_environment(tmp_path / "env", _git_install("a" * 40)))
    checkout, unrelated = tmp_path / "Gym", tmp_path / "unrelated"
    (checkout / "nemo_gym").mkdir(parents=True)
    unrelated.mkdir()

    assert installed_gym_revision(gym, {"PYTHONPATH": os.pathsep.join([str(unrelated), str(checkout)])}) is None
    # The Gym tasks image sets an empty PYTHONPATH.
    for harmless in ("", str(unrelated)):
        assert installed_gym_revision(gym, {"PYTHONPATH": harmless}) == "a" * 40


def test_no_commit_is_reported_when_two_pythons_in_the_environment_have_gym(tmp_path: Path) -> None:
    gym = _gym_environment(tmp_path, _git_install("a" * 40))
    shutil.copytree(tmp_path / "lib" / "python3.13", tmp_path / "lib" / "python3.14")

    assert installed_gym_revision(str(gym), {}) is None


#: Verbatim from a real `legal_agent_bench` startup timeout. Gym polls
#: repeatedly, so the *last* line is the live one — earlier lines name servers that have since come
#: up, and reporting those would send the reader after servers that are fine.
_REAL_ENV_LOG = """\
Waiting for servers to spin up
Checking for HTTP server statuses.
0 / 4 servers ready. Waiting for servers to spin up: ['simple_agent', 'legal_agent_bench', \
'legal_agent_bench_harbor_agent', 'policy_model']
2 / 4 servers ready. Waiting for servers to spin up: ['legal_agent_bench', 'policy_model']
3 / 4 servers ready. Waiting for servers to spin up: ['legal_agent_bench']
"""


#: Verbatim shape of a `legal_agent_bench` rollout whose Harbor agent died before running: Gym
#: recorded a normal-looking rollout with reward 0.0 and wrote nothing to the failures sidecar.
_EMPTY_RESPONSE = {
    "id": "resp_f63c4c78",
    "model": "stub-model",
    "object": "response",
    "output": [],
    "usage": {"input_tokens": 0, "output_tokens": 0, "total_tokens": 0},
}
#: The same field for a rollout where the model really answered (mcqa).
_REAL_RESPONSE = {
    "id": "resp_aaa",
    "object": "response",
    "output": [{"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "\\boxed{B}"}]}],
    "usage": {"input_tokens": 1, "output_tokens": 1, "total_tokens": 2},
}


def _two_tasks_and_map(tmp_path: Path):
    dataset = tmp_path / "ds.jsonl"
    dataset.write_text(
        json.dumps({"responses_create_params": {"input": "first question"}})
        + "\n"
        + json.dumps({"responses_create_params": {"input": "second question"}})
        + "\n",
        encoding="utf-8",
    )
    tasks = discover_gym_tasks(dataset)
    return tasks, materialize_dataset(tasks, tmp_path / "gym_input.jsonl")


def test_token_usage_keys_match_the_openai_schemas_they_mirror() -> None:
    """The keys are *wire-format* field names, cross-checked here against their source of truth.

    Raised in review of #1295: could these come from Gym directly? No — this runtime never imports
    `nemo_gym` (it shells out to the CLI, and nemo-helix excludes Ray by constraint), and the
    names are not Gym's anyway. They are OpenAI's, and `openai` *is* a dependency here.

    Deliberately a test rather than deriving the tuple at import time. What we match is the JSON a
    Gym rollout record carries, which is stable regardless of how the `openai` package organises its
    Python classes — importing `openai.types.responses.response_usage` into the runtime to obtain
    five string literals would trade a stable thing for a fragile one, and break the whole runner if
    that module ever moves. This way a genuinely new token field fails one test instead.
    """
    from openai.types.completion_usage import CompletionUsage
    from openai.types.responses.response_usage import ResponseUsage

    upstream = {field for field in CompletionUsage.model_fields if field.endswith("_tokens")} | {
        field for field in ResponseUsage.model_fields if field.endswith("_tokens")
    }
    assert set(_TOKEN_USAGE_KEYS) == upstream, (
        "the token-count keys have drifted from the OpenAI usage schemas they mirror; a field added "
        "upstream means a real model call could be reported in a key this runtime does not read"
    )
    # The input-side subset is a semantic judgement neither schema encodes: these are the counts a
    # call cannot avoid spending, because it always sends a prompt.
    assert set(_INPUT_TOKEN_KEYS) < set(_TOKEN_USAGE_KEYS)
    assert set(_INPUT_TOKEN_KEYS) == {"total_tokens", "input_tokens", "prompt_tokens"}


def test_agent_never_ran_detects_the_empty_zero_token_rollout() -> None:
    assert _agent_never_ran({"response": _EMPTY_RESPONSE, "reward": 0.0}) is True


def test_agent_never_ran_is_false_when_the_model_actually_answered() -> None:
    assert _agent_never_ran({"response": _REAL_RESPONSE, "reward": 1.0}) is False


def test_agent_never_ran_is_false_for_a_legitimately_empty_answer() -> None:
    # A model may answer with nothing and earn 0.0. Tokens were still spent, so it ran — treating
    # this as a failure would reclassify real (bad) results as broken ones.
    spent = {"output": [], "usage": {"input_tokens": 120, "output_tokens": 0, "total_tokens": 120}}
    assert _agent_never_ran({"response": spent, "reward": 0.0}) is False


@pytest.mark.parametrize(
    "output",
    [
        pytest.param("the agent answered in plain text", id="string"),
        pytest.param({"text": "the agent answered"}, id="mapping"),
        pytest.param([{"type": "message"}], id="list"),
    ],
)
def test_agent_never_ran_is_false_for_any_non_empty_output_shape(output: object) -> None:
    # `output` is not contractually a list. An earlier version special-cased lists, so a plain-string
    # or single-mapping answer with zero reported tokens was misread as "the agent never ran" — which
    # fails a trial that ran fine, and fails the whole run when every trial looks like that.
    zero = {"input_tokens": 0, "output_tokens": 0, "total_tokens": 0}
    assert _agent_never_ran({"response": {"output": output, "usage": zero}}) is False


@pytest.mark.parametrize(
    ("usage", "expected"),
    [
        # Chat Completions vocabulary: 12 prompt tokens prove the model was called, even though the
        # Responses-API key names are absent. Reading only one vocabulary made this read as zero.
        pytest.param({"prompt_tokens": 12, "completion_tokens": 0}, False, id="chat-vocab-nonzero"),
        pytest.param({"prompt_tokens": 0, "completion_tokens": 0}, True, id="chat-vocab-zero"),
        pytest.param({"input_tokens": 0, "output_tokens": 0, "total_tokens": 0}, True, id="responses-vocab-zero"),
        # Naming none of the recognized keys proves nothing either way, so do not reclassify.
        pytest.param({}, False, id="empty-usage-proves-nothing"),
        pytest.param({"cost_usd": 0.0}, False, id="unrecognized-keys-only"),
        # Output-side counts alone prove nothing: zero output tokens is what an empty answer looks
        # like. Only an input-side count can show the model was never reached, because a call always
        # sends a prompt. These three shapes each used to be misread as "never ran".
        pytest.param({"output_tokens": 0}, False, id="output-side-only"),
        pytest.param({"completion_tokens": 0}, False, id="completion-only"),
        pytest.param({"prompt_tokens": 12, "completion_tokens": 0}, False, id="real-call-empty-answer"),
    ],
)
def test_agent_never_ran_requires_stated_zero_usage(usage: dict, expected: bool) -> None:
    assert _agent_never_ran({"response": {"output": [], "usage": usage}}) is expected


def test_agent_never_ran_is_false_without_usage_to_corroborate() -> None:
    # No usage block means we cannot tell "never called" from "answered with nothing"; other runners
    # populate `response` differently and must not be reclassified on a guess.
    assert _agent_never_ran({"response": {"output": []}, "reward": 0.0}) is False
    assert _agent_never_ran({"response": "Lyon", "reward": 0.0}) is False


@pytest.mark.parametrize(
    ("usage", "expected"),
    [
        (
            {"prompt_tokens": 10, "completion_tokens": 2, "prompt_tokens_details": {"cached_tokens": 3}},
            {"prompt_tokens": 10, "completion_tokens": 2, "total_tokens": 12, "cache_read_tokens": 3},
        ),
        (
            {
                "input_tokens": 5,
                "output_tokens": 2,
                "cache_creation_input_tokens": 1,
                "cache_read_input_tokens": 4,
            },
            {
                "prompt_tokens": 10,
                "completion_tokens": 2,
                "total_tokens": 12,
                "cache_creation_tokens": 1,
                "cache_read_tokens": 4,
            },
        ),
        ({"input_tokens": 0, "output_tokens": 0}, {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}),
        ({"input_tokens": True, "output_tokens": "2"}, {}),
    ],
)
def test_gym_usage_is_captured_as_typed_measurements(usage: dict, expected: dict) -> None:
    measurements = _usage_measurements({"response": {"usage": usage}})

    assert measurements.model_dump(exclude_none=True) == expected


def test_gym_usage_prefers_chat_aliases() -> None:
    measurements = _usage_measurements(
        {
            "response": {
                "usage": {
                    "prompt_tokens": 10,
                    "input_tokens": 1,
                    "completion_tokens": 2,
                    "output_tokens": 9,
                    "total_tokens": 999,
                }
            }
        }
    )

    assert measurements == TrialMeasurements(prompt_tokens=10, completion_tokens=2)


def test_gym_usage_measurements_empty_when_response_or_usage_is_unusable() -> None:
    assert _usage_measurements({}) == TrialMeasurements()
    assert _usage_measurements({"response": "Lyon"}) == TrialMeasurements()
    assert _usage_measurements({"response": {"usage": None}}) == TrialMeasurements()


def test_gym_usage_omits_ambiguous_prompt_cache(caplog: pytest.LogCaptureFixture) -> None:
    measurements = _usage_measurements(
        {
            NG_TASK_INDEX: 0,
            NG_ROLLOUT_INDEX: 1,
            "response": {
                "usage": {
                    "input_tokens": 8,
                    "output_tokens": 4,
                    "input_tokens_details": {"cached_tokens": 2},
                    "cache_read_input_tokens": 2,
                }
            },
        }
    )

    assert measurements == TrialMeasurements(completion_tokens=4)
    assert "both inclusive cache details and separate cache fields" in caplog.text


@pytest.mark.parametrize(
    ("usage", "expected"),
    [
        pytest.param(
            {
                "input_tokens": 5,
                "output_tokens": 2,
                "input_tokens_details": {"cached_tokens": None},
                "cache_read_input_tokens": 4,
            },
            TrialMeasurements(prompt_tokens=9, completion_tokens=2, cache_read_tokens=4),
            id="null-inclusive-placeholder",
        ),
        pytest.param(
            {
                "input_tokens": 5,
                "output_tokens": 2,
                "input_tokens_details": {"cached_tokens": 4},
                "cache_read_input_tokens": None,
            },
            TrialMeasurements(prompt_tokens=5, completion_tokens=2, cache_read_tokens=4),
            id="null-separate-placeholder",
        ),
    ],
)
def test_gym_usage_ignores_null_cache_format_placeholders(
    usage: dict,
    expected: TrialMeasurements,
) -> None:
    assert _usage_measurements({"response": {"usage": usage}}) == expected


def test_gym_warn_invalid_usage_counts_logs_malformed_fields(caplog: pytest.LogCaptureFixture) -> None:
    _warn_invalid_usage_counts(
        {NG_TASK_INDEX: 0, NG_ROLLOUT_INDEX: 1},
        {"prompt_tokens": True, "prompt_tokens_details": {"cached_tokens": -1}},
    )

    assert "prompt_tokens=True" in caplog.text
    assert "prompt_tokens_details.cached_tokens=-1" in caplog.text


def test_missing_results_file_names_the_logs_instead_of_raising_filenotfound(tmp_path: Path) -> None:
    # Raised by review on #1295. `ensure_fresh_output` deletes any stale file before the run and
    # `_collect_rollouts` already raised on a non-zero exit, so an absent file here means Gym
    # reported success and wrote nothing. Opening it regardless gives a bare FileNotFoundError
    # naming a path the reader has no reason to recognise.
    tasks, index_map = _two_tasks_and_map(tmp_path)
    missing = tmp_path / "rollouts.jsonl"
    assert not missing.exists()

    with pytest.raises(RuntimeError) as excinfo:
        trials_from_rollouts(missing, tasks, index_map, run_id="default-run")

    message = str(excinfo.value)
    assert "wrote no results" in message
    assert "gym_eval.stdout.log" in message
    assert "gym_env.log" in message


def test_all_rollouts_empty_fails_the_run_instead_of_reporting_zeros(tmp_path: Path) -> None:
    # The legal_agent_bench case: "completed" trials scoring 0.0 that measured nothing at all.
    # Two attempts per task, so trial and task counts differ and the message has to state both —
    # "4 trials" alone reads as four tasks to anyone reasoning in tasks.
    tasks, index_map = _two_tasks_and_map(tmp_path)
    bundle = tmp_path / "rollouts.jsonl"
    bundle.write_text(
        "\n".join(
            json.dumps({NG_TASK_INDEX: task, NG_ROLLOUT_INDEX: attempt, "response": _EMPTY_RESPONSE, "reward": 0.0})
            for task in (0, 1)
            for attempt in (0, 1)
        )
        + "\n",
        encoding="utf-8",
    )

    with pytest.raises(RuntimeError) as excinfo:
        trials_from_rollouts(bundle, tasks, index_map, run_id="default-run")

    message = str(excinfo.value)
    assert "never called" in message
    # Counted in both units: 4 attempts across 2 tasks. Reporting only trials invites reading the
    # run as four times bigger than it was.
    assert "4 trial(s)" in message
    assert "2 task(s)" in message
    # Points at the log that carries the environment's own traceback, not just the results file.
    assert "gym_env.log" in message
    # Evaluator's vocabulary in the prose: "rollout" is Gym's word for an attempt, and this message
    # is read by people working in trials and tasks. Paths are exempt — `rollouts.jsonl` is the real
    # filename and has to be quotable verbatim to be useful.
    prose = " ".join(word for word in message.split() if "/" not in word)
    assert "rollout" not in prose.lower()


def test_an_unattributed_failure_prevents_the_all_empty_raise(tmp_path: Path) -> None:
    # Raised in review of #1295: the guard covered unattributed *successes* but not unattributed
    # *failures*. Both are invisible to len(trials) for the same reason — neither becomes a trial —
    # and a failure record is a diagnosis in its own right (an OOM-killed agent here). Claiming
    # "nothing was measured" while the environment recorded one is false.
    tasks, index_map = _two_tasks_and_map(tmp_path)
    bundle = tmp_path / "rollouts.jsonl"
    bundle.write_text(
        json.dumps({NG_TASK_INDEX: 0, NG_ROLLOUT_INDEX: 0, "response": _EMPTY_RESPONSE, "reward": 0.0}) + "\n",
        encoding="utf-8",
    )
    # No NG_TASK_INDEX, so it is counted but never attributed to a task.
    (tmp_path / "rollouts_failures.jsonl").write_text(
        json.dumps({"error": "agent OOM-killed mid-episode"}) + "\n", encoding="utf-8"
    )

    trials = trials_from_rollouts(bundle, tasks, index_map, run_id="default-run")

    assert [trial.status for trial in trials] == [AgentEvalTrialStatus.FAILED]


def test_an_unattributed_rollout_prevents_the_all_empty_raise(tmp_path: Path) -> None:
    # A record Gym collected but that carried no usable _ng_task_index never becomes a trial, so it
    # is invisible to len(trials). It is still a rollout, and it may have run perfectly well —
    # raising "nothing was measured" while one exists would be false.
    tasks, index_map = _two_tasks_and_map(tmp_path)
    bundle = tmp_path / "rollouts.jsonl"
    bundle.write_text(
        json.dumps({NG_TASK_INDEX: 0, NG_ROLLOUT_INDEX: 0, "response": _EMPTY_RESPONSE, "reward": 0.0})
        + "\n"
        # no NG_TASK_INDEX: unattributable, but a real rollout with real token usage
        + json.dumps({NG_ROLLOUT_INDEX: 0, "response": _REAL_RESPONSE, "reward": 1.0})
        + "\n",
        encoding="utf-8",
    )

    trials = trials_from_rollouts(bundle, tasks, index_map, run_id="default-run")

    assert [trial.status for trial in trials] == [AgentEvalTrialStatus.FAILED]


def test_startup_timeout_does_not_claim_an_unknown_server_when_gym_named_none(tmp_path: Path) -> None:
    # Gym can print a readiness line with an empty list. Reporting "waiting on: unknown" contradicts
    # the counts in the same sentence; say only what is known.
    message = GymAgentTaskRunner(config=_config())._startup_timeout_message(
        "0 / 4 servers ready. Waiting for servers to spin up: []", tmp_path / "gym_env.log"
    )
    assert "unknown" not in message
    assert "did not name which remained outstanding" in message


def test_empty_rollouts_alongside_a_sidecar_failure_do_not_raise(tmp_path: Path) -> None:
    # A run that also recorded a real failure is not "nothing ran": that trial carries its own
    # diagnosis (here a verifier timeout, from an attempt that may well have reached the model), and
    # raising would discard it in favour of a vaguer message — while also miscounting the run as
    # "All 1 rollout(s)" when two attempts happened.
    tasks, index_map = _two_tasks_and_map(tmp_path)
    bundle = tmp_path / "rollouts.jsonl"
    bundle.write_text(
        json.dumps({NG_TASK_INDEX: 0, NG_ROLLOUT_INDEX: 0, "response": _EMPTY_RESPONSE, "reward": 0.0}) + "\n",
        encoding="utf-8",
    )
    (tmp_path / "rollouts_failures.jsonl").write_text(
        json.dumps({NG_TASK_INDEX: 1, NG_ROLLOUT_INDEX: 0, "error": "verifier timeout"}) + "\n",
        encoding="utf-8",
    )

    trials = trials_from_rollouts(bundle, tasks, index_map, run_id="default-run")

    assert {trial.task_id for trial in trials} == {tasks[0].id, tasks[1].id}
    assert all(trial.status is AgentEvalTrialStatus.FAILED for trial in trials)
    # The sidecar's own diagnosis survives rather than being replaced by the empty-rollout message.
    sidecar = next(trial for trial in trials if trial.task_id == tasks[1].id)
    assert sidecar.metadata["gym_failure"] == "verifier timeout"


def test_external_scoring_captures_masked_rollouts_and_reports_no_reward(tmp_path: Path) -> None:
    tasks, index_map = _two_tasks_and_map(tmp_path)
    rows = [
        (0, 0, {"response": _REAL_RESPONSE, "reward": 0.0, "mask_sample": True}),
        (0, 1, {"response": _REAL_RESPONSE, "reward": 0.0, "mask_sample": True, "failure_kind": "session_lost"}),
        (1, 0, {"response": _EMPTY_RESPONSE, "reward": 0.0, "mask_sample": True}),
        (1, 1, {"response": _REAL_RESPONSE, "reward": 1.0, "reward_components": {"exact": 1.0}}),
        # An agent that swallowed its model error: an empty message, no usage, no failure named.
        (
            1,
            2,
            {
                "response": {"output": [{"type": "message", "content": [{"text": ""}]}]},
                "reward": 0.0,
                "mask_sample": True,
            },
        ),
    ]
    (bundle := tmp_path / "rollouts.jsonl").write_text(
        "".join(json.dumps({NG_TASK_INDEX: t, NG_ROLLOUT_INDEX: r, **row}) + "\n" for t, r, row in rows)
    )

    trials = trials_from_rollouts(bundle, tasks, index_map, run_id="default", scoring="external")

    assert [(trial.status, trial.error.type if trial.error else None) for trial in trials] == [
        (AgentEvalTrialStatus.COMPLETED, None),
        (AgentEvalTrialStatus.PARTIAL, "session_lost"),
        (AgentEvalTrialStatus.FAILED, AGENT_NEVER_RAN_ERROR_TYPE),
        (AgentEvalTrialStatus.COMPLETED, None),
        (AgentEvalTrialStatus.PARTIAL, EMPTY_CAPTURE_ERROR_TYPE),
    ]
    assert all(trial.metadata["reward"] is None for trial in trials)
    assert "nemo.gym.reward" not in json.dumps(_trace(trials[0]))
    assert all(trial.metadata[SCORED_OUTSIDE_HELIX] is True for trial in trials)
    assert "reward_components" not in trials[3].metadata
    assert [rollout_failure(json.loads(line), scoring="external") for line in bundle.read_text().splitlines()] == [
        None,
        "session_lost",
        AGENT_NEVER_RAN_ERROR_TYPE,
        None,
        EMPTY_CAPTURE_ERROR_TYPE,
    ]
    # Without the setting, the same masked rollout is an error, as before.
    default, *_, scored, _ = trials_from_rollouts(bundle, tasks, index_map, run_id="default")
    assert default.error == TrialError(type=UNKNOWN_ERROR_TYPE, message=None)
    assert SCORED_OUTSIDE_HELIX not in default.metadata
    assert "nemo.gym.reward" in json.dumps(_trace(scored))


@pytest.mark.parametrize(
    ("response", "answered"),
    [
        pytest.param("Paris", True, id="string-response"),
        pytest.param({"output": "Paris"}, True, id="string-output"),
        pytest.param({"output": {"text": "Paris"}}, True, id="mapping-output"),
        pytest.param({"output": {"type": "message", "content": "Paris"}}, True, id="message-output"),
        pytest.param({"output": [], "output_text": "Paris"}, True, id="output-text"),
        pytest.param(_REAL_RESPONSE, True, id="responses-list"),
        pytest.param(None, False, id="null"),
        pytest.param("", False, id="empty-string"),
        pytest.param({}, False, id="no-output"),
        pytest.param({"output": "  \n"}, False, id="blank-output"),
        pytest.param({"output": [{"type": "message", "content": [{"text": " "}]}]}, False, id="blank-message"),
        pytest.param({"output": [{"type": "function_call", "name": "search"}]}, False, id="tool-calls-only"),
    ],
)
def test_external_scoring_captures_only_rollouts_with_an_answer(tmp_path: Path, response: Any, answered: bool) -> None:
    tasks, index_map = _two_tasks_and_map(tmp_path)
    record = {NG_TASK_INDEX: 0, NG_ROLLOUT_INDEX: 0, "reward": 0.0, "mask_sample": True, "response": response}
    (bundle := tmp_path / "rollouts.jsonl").write_text(json.dumps(record) + "\n")

    (trial,) = trials_from_rollouts(bundle, tasks, index_map, run_id="default", scoring="external")

    expected = None if answered else EMPTY_CAPTURE_ERROR_TYPE
    assert (trial.error.type if trial.error else None) == expected
    assert rollout_failure(record, scoring="external") == expected


@pytest.mark.parametrize("masked", [False, True])
def test_some_rollouts_empty_fails_only_those_trials(tmp_path: Path, masked: bool) -> None:
    # A partially broken run still measured something; the trials that ran are worth keeping.
    tasks, index_map = _two_tasks_and_map(tmp_path)
    bundle = tmp_path / "rollouts.jsonl"
    bundle.write_text(
        json.dumps(
            {NG_TASK_INDEX: 0, NG_ROLLOUT_INDEX: 0, "response": _EMPTY_RESPONSE, "reward": 0.0, "mask_sample": masked}
        )
        + "\n"
        + json.dumps({NG_TASK_INDEX: 1, NG_ROLLOUT_INDEX: 0, "response": _REAL_RESPONSE, "reward": 1.0})
        + "\n",
        encoding="utf-8",
    )

    trials = trials_from_rollouts(bundle, tasks, index_map, run_id="default-run")

    by_task = {trial.task_id: trial for trial in trials}
    empty = by_task[tasks[0].id]
    real = by_task[tasks[1].id]
    assert empty.status is AgentEvalTrialStatus.FAILED
    assert empty.measurements == TrialMeasurements(prompt_tokens=0, completion_tokens=0)
    # The reward Gym reported is withheld so it cannot be averaged in as a real 0.0...
    assert empty.metadata["reward"] is None
    # ...but the reason is recorded.
    assert "never called" in empty.metadata["gym_failure"]
    # Without an error the summary leaves the trial out of error_trial_ids and Intake shows it as a success.
    assert empty.error == TrialError(type=AGENT_NEVER_RAN_ERROR_TYPE, message=empty.metadata["gym_failure"])
    assert real.status is AgentEvalTrialStatus.COMPLETED
    assert real.error is None
    assert real.measurements == TrialMeasurements(prompt_tokens=1, completion_tokens=1)
    assert real.metadata["reward"] == 1.0


def test_pending_servers_reports_the_last_poll_not_the_first() -> None:
    assert pending_servers(_REAL_ENV_LOG) == (3, 4, ("legal_agent_bench",))


def test_pending_servers_is_none_when_gym_never_reported_readiness() -> None:
    # Gym died during composition or dependency install; there is no pending set to report, which
    # must not be confused with "nothing pending".
    assert pending_servers("NeMo Gym is starting a new Ray cluster...\nerror: No solution found\n") is None


def test_startup_timeout_names_the_server_that_did_not_come_up(tmp_path: Path) -> None:
    # The bare "servers not ready" message sent the reader to a log dominated by the three servers
    # that started fine. Gym knew which one was outstanding the whole time.
    runner = GymAgentTaskRunner(
        config=GymRuntimeConfig(
            agent="simple_agent",
            agent_config="cfg.yaml",
            resources_server="legal_agent_bench",
            startup_timeout_s=240.0,
        )
    )

    message = runner._startup_timeout_message(_REAL_ENV_LOG, tmp_path / "gym_env.log")

    assert "legal_agent_bench" in message
    assert "3 of 4" in message
    # The knob to change, not just the fact that a limit was hit.
    assert "startup_timeout_s" in message
    assert str(tmp_path / "gym_env.log") in message


def test_startup_timeout_says_so_when_gym_never_reported_readiness(tmp_path: Path) -> None:
    message = GymAgentTaskRunner(config=_config())._startup_timeout_message(
        "NeMo Gym is starting a new Ray cluster...\n", tmp_path / "gym_env.log"
    )
    assert "never reported server readiness" in message
    # Still names the environment, which is the one thing the reader always needs.
    assert "mcqa" in message


def test_startup_timeout_includes_errors_before_repeated_readiness_polls(tmp_path: Path) -> None:
    error = "(mcqa) PermissionError: cannot create server environment"
    poll = "0 / 4 servers ready. Waiting for servers to spin up: ['simple_agent', 'mcqa', 'mcqa_simple_agent', 'policy_model']"
    transcript = error + "\n" + (poll + "\n") * 100

    message = GymAgentTaskRunner(config=_config())._startup_timeout_message(transcript, tmp_path / "gym_env.log")

    assert error in message
    assert "0 of 4" in message
    assert poll not in message


def test_startup_timeout_bounds_inline_startup_output(tmp_path: Path) -> None:
    transcript = "old diagnostic\n" + "\n".join("x" * 1000 for _ in range(LOG_TAIL_LINES + 1))

    message = GymAgentTaskRunner(config=_config())._startup_timeout_message(transcript, tmp_path / "gym_env.log")
    startup_output = message.split("characters) ---\n", 1)[1]

    assert "old diagnostic" not in startup_output
    assert len(startup_output) == 16000


# As uv 0.11 printed it under `gym env start` on a deployment whose SSL_CERT_FILE held a private CA.
_UV_CA_FAILURE = (
    "(mcqa) error: Failed to install seed packages into virtual environment\n"
    "(mcqa)   cause: No solution found when resolving: `pip`\n"
    "(mcqa)   cause: Failed to fetch: https://pypi.org/simple/pip/\n"
    "(mcqa)   cause: invalid peer certificate: UnknownIssuer"
)


@pytest.mark.asyncio
async def test_early_exit_carries_the_reason_gym_printed(tmp_path: Path) -> None:
    # Observed on a deployment whose SSL_CERT_FILE held only a private CA: uv could not reach PyPI,
    # and the job failed with nothing but "`gym env start` exited early", the log on job storage.
    env_log = tmp_path / "gym_env.log"
    script = f"cat <<'EOF'\n{_UV_CA_FAILURE}\nProcess `mcqa` finished unexpectedly!\nEOF\nexit 3\n"
    proc = await asyncio.create_subprocess_exec(
        "sh", "-c", script, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT
    )
    pump = asyncio.create_task(pump_stream(proc.stdout, env_log, label="gym env start"))
    await proc.wait()

    with pytest.raises(RuntimeError) as excinfo:
        await GymAgentTaskRunner(config=_config())._wait_for_servers(env_log, proc, pump)

    message = str(excinfo.value)
    assert "exited early (rc=3)" in message
    assert "invalid peer certificate: UnknownIssuer" in message
    assert "Process `mcqa` finished unexpectedly!" in message
    assert str(env_log) in message


def test_early_exit_shows_an_error_that_other_servers_pushed_out_of_the_tail(tmp_path: Path) -> None:
    # One component's install fails while the others keep downloading, so its error can be hundreds
    # of lines above the end of the log.
    noise = "\n".join(f"(policy_model) Downloading package-{i}" for i in range(LOG_TAIL_LINES * 5))
    transcript = f"{_UV_CA_FAILURE}\n{noise}\nProcess `mcqa` finished unexpectedly!"

    message = GymAgentTaskRunner(config=_config())._early_exit_message(transcript, tmp_path / "gym_env.log", 1)

    tail, first_error = message.split("--- first error in startup output ---", 1)
    assert "Process `mcqa` finished unexpectedly!" in tail
    assert "invalid peer certificate: UnknownIssuer" not in tail
    # Last, because the task record on Kubernetes keeps only the end of the pod log.
    assert "invalid peer certificate: UnknownIssuer" in first_error


def test_early_exit_does_not_repeat_an_error_already_in_the_tail(tmp_path: Path) -> None:
    message = GymAgentTaskRunner(config=_config())._early_exit_message(_UV_CA_FAILURE, tmp_path / "gym_env.log", 1)

    assert "first error" not in message
    assert message.count("UnknownIssuer") == 1


def _traceback(prefix: str, frames: int, exception: str) -> list[str]:
    lines = [f"{prefix}Traceback (most recent call last):"]
    for frame in range(frames):
        lines += [f'{prefix}  File "/app/server.py", line {frame}, in step_{frame}', f"{prefix}    step_{frame + 1}()"]
    return [*lines, f"{prefix}{exception}"]


def test_early_exit_keeps_the_exception_that_ends_a_long_traceback(tmp_path: Path) -> None:
    # Six frames put the exception past a 12-line window; the frames alone don't say what failed.
    exception = "PermissionError: [Errno 13] cannot create server environment: '/opt/Gym'"
    traceback = _traceback("(mcqa) ", 6, exception)
    noise = [f"(policy_model) Downloading package-{i}" for i in range(LOG_TAIL_LINES + 10)]
    transcript = "\n".join([*traceback, *noise, "Process `mcqa` finished unexpectedly!"])

    message = GymAgentTaskRunner(config=_config())._early_exit_message(transcript, tmp_path / "gym_env.log", 1)

    first_error = message.split("--- first error in startup output ---", 1)[1]
    assert "(mcqa) Traceback (most recent call last):" in first_error
    assert f"(mcqa) {exception}" in first_error
    assert "line(s) omitted" in first_error
    assert len(first_error.strip().splitlines()) <= FIRST_ERROR_CONTEXT_LINES


def test_early_exit_reads_a_traceback_through_other_servers_output(tmp_path: Path) -> None:
    # Servers start in parallel, so another server's lines can land between a traceback's frames.
    exception = "RuntimeError: resources server failed to bind"
    frames = _traceback("(mcqa) ", 2, exception)
    interleaved = [frames[0], "(policy_model) Downloading pyarrow", *frames[1:]]
    noise = [f"(policy_model) Downloading package-{i}" for i in range(LOG_TAIL_LINES + 10)]
    transcript = "\n".join([*interleaved, *noise])

    message = GymAgentTaskRunner(config=_config())._early_exit_message(transcript, tmp_path / "gym_env.log", 1)

    first_error = message.split("--- first error in startup output ---", 1)[1]
    assert f"(mcqa) {exception}" in first_error
    assert "Downloading pyarrow" not in first_error


def test_early_exit_finds_a_traceback_end_far_below_its_start(tmp_path: Path) -> None:
    # Heavy parallel installs can put hundreds of other servers' lines between a traceback's frames.
    exception = "RuntimeError: resources server failed to bind"
    frames = _traceback("(mcqa) ", 3, exception)
    spread: list[str] = []
    for frame in frames:
        spread += [frame, *(f"(policy_model) Downloading package-{i}" for i in range(300))]

    message = GymAgentTaskRunner(config=_config())._early_exit_message("\n".join(spread), tmp_path / "gym_env.log", 1)

    first_error = message.split("--- first error in startup output ---", 1)[1]
    assert "(mcqa) Traceback (most recent call last):" in first_error
    assert f"(mcqa) {exception}" in first_error
    assert "Downloading" not in first_error


def _first_error_section(transcript_lines: list[str], tmp_path: Path) -> str:
    noise = [f"(policy_model) Downloading package-{i}" for i in range(LOG_TAIL_LINES + 10)]
    message = GymAgentTaskRunner(config=_config())._early_exit_message(
        "\n".join([*transcript_lines, *noise]), tmp_path / "gym_env.log", 1
    )
    return message.split("--- first error in startup output ---\n", 1)[1]


def test_early_exit_keeps_every_line_of_a_report_that_fits(tmp_path: Path) -> None:
    # Exactly at the limit: nothing is omitted, so no line may be dropped and no marker shown.
    report = [
        "(mcqa) error: Failed to install",
        *(f"(mcqa)   cause: reason {i}" for i in range(FIRST_ERROR_CONTEXT_LINES - 1)),
    ]

    first_error = _first_error_section(report, tmp_path)

    assert first_error.strip().splitlines() == report


def test_early_exit_shortens_a_long_line_without_losing_the_exception(tmp_path: Path) -> None:
    # One frame repeats a huge value; the exception after it must still be shown.
    exception = "ValueError: config rejected"
    report = [
        "(mcqa) Traceback (most recent call last):",
        '(mcqa)   File "/app/server.py", line 3, in start',
        f"(mcqa)     load({'x' * 50_000!r})",
        f"(mcqa) {exception}",
    ]

    first_error = _first_error_section(report, tmp_path)

    assert f"(mcqa) {exception}" in first_error
    assert "characters omitted)" in first_error
    assert all(len(line) <= FIRST_ERROR_LINE_MAX_CHARS for line in first_error.splitlines())


def test_early_exit_keeps_both_ends_of_a_long_exception_line(tmp_path: Path) -> None:
    # The part of an exception line that explains it often comes after a long value.
    cause = "because the policy server refused the connection"
    exception = f"RuntimeError: startup failed for {'y' * 5_000} {cause}"
    report = [
        "(mcqa) Traceback (most recent call last):",
        '(mcqa)   File "/app/server.py", line 3, in start',
        f"(mcqa) {exception}",
    ]

    first_error = _first_error_section(report, tmp_path)
    exception_line = first_error.strip().splitlines()[-1]

    assert exception_line.startswith("(mcqa) RuntimeError: startup failed for ")
    assert exception_line.endswith(cause)
    assert len(exception_line) <= FIRST_ERROR_LINE_MAX_CHARS
    omitted = int(exception_line.split(" ... (", 1)[1].split(" characters omitted", 1)[0])
    assert omitted == len(f"(mcqa) {exception}") - len(
        exception_line.replace(f" ... ({omitted} characters omitted) ... ", "")
    )


def test_early_exit_shows_an_error_that_long_lines_pushed_past_the_character_limit(tmp_path: Path) -> None:
    # The error is among the last 40 lines, but the long lines after it fill the character limit.
    long_lines = [f"(policy_model) {'z' * 2_000} {i}" for i in range(10)]
    transcript = "\n".join([*_UV_CA_FAILURE.splitlines(), *long_lines])

    message = GymAgentTaskRunner(config=_config())._early_exit_message(transcript, tmp_path / "gym_env.log", 1)

    tail, first_error = message.split("--- first error in startup output ---", 1)
    assert "invalid peer certificate: UnknownIssuer" not in tail
    assert "invalid peer certificate: UnknownIssuer" in first_error


def test_early_exit_ignores_gym_deprecation_text_that_mentions_errors(tmp_path: Path) -> None:
    # Gym's startup warning talks about errors without being one; only a line that starts an error
    # report should be pulled out of the log.
    warning = "To make this an error now, set error_on_agent_without_environment_server: true in your config."
    transcript = warning + "\n" + "\n".join("(mcqa) ok" for _ in range(LOG_TAIL_LINES))

    message = GymAgentTaskRunner(config=_config())._early_exit_message(transcript, tmp_path / "gym_env.log", 1)

    assert "first error" not in message


@pytest.mark.asyncio
async def test_collection_failure_points_at_the_server_log_too(tmp_path: Path) -> None:
    # Observed on wmt_translation: `gym eval run` reports a bare HTTP 500 from the resources-server
    # while the traceback explaining it (PermissionError on a hardcoded /opt/Gym path) is only in
    # gym_env.log. Naming just the two eval logs sends the reader to the one place the cause is not.
    runner = GymAgentTaskRunner(config=_config())
    gym = _stub_gym(tmp_path, exit_code=1, message="ClientResponseError: 500, Internal Server Error")

    with pytest.raises(RuntimeError) as excinfo:
        await runner._collect_rollouts(gym, [], tmp_path / "in.jsonl", tmp_path / "out.jsonl", tmp_path, {})

    message = str(excinfo.value)
    assert str(tmp_path / "gym_env.log") in message
    assert str(tmp_path / "gym_eval.stdout.log") in message


_READY = "All 1 / 1 servers ready! Polling every 60s\n"


def _bind_line(address: str, prefix: str = "") -> str:
    return f"{prefix}INFO:     Uvicorn running on http://{address} (Press CTRL+C to quit)\n"


def _stub_listeners(
    monkeypatch: pytest.MonkeyPatch, *listeners: tuple[str, int], error: Exception | None = None
) -> None:
    """Replace the socket lookup with these listeners, or make it fail."""

    def net_connections(kind: str) -> list[SimpleNamespace]:
        if error is not None:
            raise error
        return [
            SimpleNamespace(status=psutil.CONN_LISTEN, laddr=SimpleNamespace(ip=ip, port=port))
            for ip, port in listeners
        ]

    stub = SimpleNamespace(
        Process=lambda pid: SimpleNamespace(net_connections=net_connections),
        Error=psutil.Error,
        CONN_LISTEN=psutil.CONN_LISTEN,
    )
    monkeypatch.setattr(gym_process, "psutil", stub)


@pytest.mark.parametrize(
    "not_ready",
    ["", "(mcqa) All 1 / 1 servers ready!\n", "0 / 1 servers ready. Waiting for servers to spin up: ['mcqa']\n"],
    ids=["no-message", "component-message", "still-waiting"],
)
def test_bound_head_waits_for_gyms_own_readiness_message(monkeypatch: pytest.MonkeyPatch, not_ready: str) -> None:
    _stub_listeners(monkeypatch, ("127.0.0.1", 14016))
    head = _bind_line("127.0.0.1:14016")

    assert gym_process.bound_head(head + not_ready, 1) is None
    # Another process can write to the shared log before Gym ends its line.
    assert gym_process.bound_head(head + "(mcqa) line 3" + _READY, 1) == ("127.0.0.1", 14016)


@pytest.mark.parametrize(
    ("ip", "probe"),
    [("127.0.0.1", "127.0.0.1"), ("0.0.0.0", "127.0.0.1"), ("::1", "[::1]"), ("::", "[::1]")],
)
def test_bound_head_uses_the_announced_port_that_gym_listens_on(
    monkeypatch: pytest.MonkeyPatch, ip: str, probe: str
) -> None:
    # Ray also listens in Gym's process, and the head can move after a bind conflict.
    _stub_listeners(monkeypatch, ("127.0.0.1", 6379), (ip, 14016))
    text = (
        _bind_line("localhost:11000")
        + _bind_line("localhost:14016", prefix="(policy_model) line 34")
        + _bind_line("127.0.0.1:8123", prefix="(mcqa) ")
        + _READY
    )
    assert gym_process.bound_head(text, 1) == (probe, 14016)


@pytest.mark.parametrize(
    ("ip", "announced"),
    [
        ("127.0.0.1", "127.0.0.1"),
        ("0.0.0.0", "0.0.0.0"),
        ("::1", "[::1]"),
        ("127.0.0.1", "localhost"),
        ("::1", "localhost"),
    ],
)
def test_bound_head_skips_another_gym_socket_on_a_component_port(
    monkeypatch: pytest.MonkeyPatch, ip: str, announced: str
) -> None:
    # Ray listens in Gym's process too. Its port can match a component's on another address, and be listed first.
    _stub_listeners(monkeypatch, ("10.0.0.5", 8123), (ip, 14016))
    text = (
        _bind_line(f"{announced}:14016", prefix="(policy_model) line 34")
        + _bind_line("127.0.0.1:8123", prefix="(mcqa) ")
        + _READY
    )
    bound = gym_process.bound_head(text, 1)
    assert bound is not None
    assert bound[1] == 14016


@pytest.mark.parametrize(
    ("bindings", "ports"),
    [
        ("", "none"),
        (_bind_line("127.0.0.1:8123", prefix="(mcqa) ") + _bind_line("127.0.0.1:70000"), "8123, 70000"),
        (_bind_line("token=EXAMPLE:12345"), "12345"),
    ],
    ids=["none-announced", "not-ours", "secret-in-host"],
)
def test_bound_head_rejects_ports_gym_does_not_own_and_names_only_ports(
    monkeypatch: pytest.MonkeyPatch, bindings: str, ports: str
) -> None:
    _stub_listeners(monkeypatch, ("127.0.0.1", 6379))

    message = rf"not listening on any announced port \({ports}\).*wrapper script, start Gym with `exec`"
    with pytest.raises(RuntimeError, match=message) as excinfo:
        gym_process.bound_head(bindings + _READY, 1)
    assert "token" not in str(excinfo.value)


def test_socket_lookup_logs_the_message_the_e2e_test_requires(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    # e2e/test_evaluator_plugin.py looks for this text, to show that inspection works in the job container.
    _stub_listeners(monkeypatch, ("127.0.0.1", 14016))
    with caplog.at_level(logging.INFO, logger=gym_process.__name__):
        gym_process.bound_head(_bind_line("127.0.0.1:14016") + _READY, 1)
    assert caplog.messages == ["Gym head found on port 14016 from its process's sockets."]


@pytest.mark.parametrize(
    ("text", "head"),
    [
        (_bind_line("s3cr3t:14016") + _bind_line("127.0.0.1:8123", prefix="(mcqa) ") + _READY, ("s3cr3t", 14016)),
        (
            _bind_line("localhost:11000") + _bind_line("localhost:14016") + _READY + _bind_line("localhost:9000"),
            ("localhost", 14016),
        ),
        (_bind_line("0.0.0.0:14016") + _READY, ("127.0.0.1", 14016)),
        (_bind_line("[::]:14016") + _READY, ("[::1]", 14016)),
        (_bind_line("127.0.0.1:14016") + "(policy_model) line 34" + _READY, ("127.0.0.1", 14016)),
    ],
    ids=["clean", "moved-port", "ipv4-wildcard", "ipv6-wildcard", "garbled-ready-line"],
)
def test_blocked_lookup_falls_back_to_the_last_clean_address(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, text: str, head: tuple[str, int]
) -> None:
    _stub_listeners(monkeypatch, error=psutil.AccessDenied())
    with caplog.at_level(logging.INFO, logger=gym_process.__name__):
        assert gym_process.bound_head(text, 1) == head
    # One warning, without the logged host, and not the message that says the lookup worked.
    assert [(record.levelname, record.getMessage()) for record in caplog.records] == [
        ("WARNING", "Cannot inspect Gym PID 1 (AccessDenied). Using port 14016 from its startup log.")
    ]


@pytest.mark.parametrize(
    "bindings",
    [
        _bind_line("token=EXAMPLE:12345", prefix="(policy_model) line 34"),
        _bind_line("127.0.0.1:8123", prefix="(mcqa) "),
    ],
    ids=["garbled-head-line", "component-only"],
)
def test_blocked_lookup_without_a_clean_address_says_what_to_allow(
    monkeypatch: pytest.MonkeyPatch, bindings: str
) -> None:
    _stub_listeners(monkeypatch, error=psutil.AccessDenied())
    with pytest.raises(RuntimeError, match=r"inspecting PID 1 failed \(AccessDenied\)\. Allow Helix") as excinfo:
        gym_process.bound_head(bindings + _READY, 1)
    assert "token" not in str(excinfo.value)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("host", "status", "message"),
    [
        ("token=EXAMPLE", 404, r"Gym head on port 12345 does not support GET /readyz \(HTTP 404\)"),
        ("token=EXAMPLE", 503, r"Gym head on port 12345 did not report ready on /readyz"),
        # HTTPX rejects these before it sends anything, and quotes the address in its own error.
        ("[token=EXAMPLE]", 200, r"Gym announced an invalid head address on port 12345"),
        ("name:token=EXAMPLE", 200, r"Gym announced an invalid head address on port 12345"),
    ],
    ids=["unsupported", "never-ready", "invalid-ipv6", "invalid-port"],
)
async def test_errors_after_a_blocked_lookup_never_show_the_logged_host(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    host: str,
    status: int,
    message: str,
) -> None:
    _stub_listeners(monkeypatch, error=psutil.AccessDenied())
    transport = httpx.MockTransport(lambda request: httpx.Response(status))
    monkeypatch.setattr(gym_process, "AsyncClient", lambda **kw: httpx.AsyncClient(transport=transport, **kw))
    env_log = tmp_path / "gym_env.log"
    env_log.write_text(_bind_line(f"{host}:12345") + _READY)
    proc = await asyncio.create_subprocess_exec("sleep", "30")
    try:
        with pytest.raises((RuntimeError, TimeoutError), match=message) as excinfo:
            await GymAgentTaskRunner(config=_config(startup_timeout_s=0.3))._wait_for_servers(
                env_log, proc, asyncio.create_task(asyncio.sleep(0))
            )
    finally:
        proc.kill()
        await proc.wait()
    assert "token" not in "".join(traceback.format_exception(excinfo.value))
    warnings = [record.getMessage() for record in caplog.records if record.levelno >= logging.WARNING]
    assert len(warnings) == 1
    assert "token" not in warnings[0]


# Stands in for `gym env start`. The head is a socket in this process; a component is one in a child, which
# exits when this process does because its stdin closes.
_FAKE_GYM = """
import socket, subprocess, sys, time

LISTEN = '''
import socket, sys
def listen(host, port=0):
    return socket.create_server((host, port), family=socket.AF_INET6 if ":" in host else socket.AF_INET)
'''
exec(LISTEN)

def announce(host, port, prefix=""):
    host = f"[{host}]" if ":" in host else host
    print(f"{prefix}INFO:     Uvicorn running on http://{host}:{port} (Press CTRL+C to quit)", flush=True)

def start_component(host, port=0):
    serve = LISTEN + "server = listen(sys.argv[1], int(sys.argv[2]))\\n"
    serve += "print(server.getsockname()[1], flush=True); sys.stdin.read()"
    child = subprocess.Popen(
        [sys.executable, "-c", serve, host, str(port)],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True, start_new_session=True,
    )
    announce(host, int(child.stdout.readline()), prefix="(mcqa) ")
    return child

def ready():
    print("All 1 / 1 servers ready! Polling every 60s", flush=True)

def fail():
    print("model unreachable", flush=True)
    sys.exit(3)
"""


@asynccontextmanager
async def _fake_gym(
    tmp_path: Path, script: str, *, until: str
) -> AsyncGenerator[tuple[Path, asyncio.subprocess.Process, asyncio.Task[None]]]:
    """Run the script as Gym and yield once its log contains ``until``."""
    env_log = tmp_path / "gym_env.log"
    proc = await asyncio.create_subprocess_exec(
        sys.executable, "-c", _FAKE_GYM + script, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT
    )
    pump = asyncio.create_task(pump_stream(proc.stdout, env_log, label="gym env start"))
    try:
        async with asyncio.timeout(20):
            while not (env_log.exists() and until in env_log.read_text(encoding="utf-8")):
                assert not pump.done(), env_log.read_text(encoding="utf-8")
                await asyncio.sleep(0.02)
        yield env_log, proc, pump
    finally:
        if proc.returncode is None:
            proc.kill()
        await proc.wait()
        await asyncio.wait_for(pump, timeout=5)


def _record_probes(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, int]]:
    from nhx_evals_sdk.agent_eval.runtimes.gym import runtime as gym_runtime

    probes: list[tuple[str, int]] = []

    async def ready(host: str, port: int) -> bool:
        probes.append((host, port))
        return True

    monkeypatch.setattr(gym_runtime, "head_ready", ready)
    return probes


def _has_ipv6_loopback() -> bool:
    try:
        with socket.create_server(("::1", 0), family=socket.AF_INET6):
            return True
    except OSError:
        return False


_needs_ipv6 = pytest.mark.skipif(not _has_ipv6_loopback(), reason="needs an IPv6 loopback address")


@pytest.mark.asyncio
@pytest.mark.parametrize("prefix", ["(policy_model) line 34", "(mcqa) "])
@pytest.mark.parametrize(
    ("head", "component", "probe"),
    [
        pytest.param("127.0.0.1", "start_component('127.0.0.1')", "127.0.0.1", id="managed-component"),
        pytest.param("127.0.0.1", "", "127.0.0.1", id="all-external"),
        pytest.param(
            "127.0.0.1", "start_component('::1', port)", "127.0.0.1", id="component-shares-the-port", marks=_needs_ipv6
        ),
        pytest.param("::1", "", "[::1]", id="ipv6-head", marks=_needs_ipv6),
    ],
)
async def test_wait_for_servers_probes_only_the_head_when_its_log_line_is_garbled(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, prefix: str, head: str, component: str, probe: str
) -> None:
    # Gym's processes share one log, so another write can land on the head's line before Uvicorn's does.
    probes = _record_probes(monkeypatch)
    script = f"""
server = listen({head!r})
port = server.getsockname()[1]
print(f"head port={{port}}.", flush=True)
child = {component or None}
announce({head!r}, port, prefix={prefix!r})
ready()
time.sleep(60)
"""
    async with _fake_gym(tmp_path, script, until=_READY.strip()) as (env_log, proc, pump):
        port = await GymAgentTaskRunner(config=_config())._wait_for_servers(env_log, proc, pump)
        expected = re.search(r"head port=(\d+)\.", env_log.read_text(encoding="utf-8"))

    assert expected is not None
    assert port == int(expected[1])
    assert probes == [(probe, port)]


@pytest.mark.asyncio
@pytest.mark.parametrize("lookup_denied", [False, True])
async def test_exit_after_closing_the_head_reports_gyms_own_reason(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, lookup_denied: bool
) -> None:
    # When a model endpoint never answers, Gym closes its head and only then reports why.
    if lookup_denied:
        _stub_listeners(monkeypatch, error=psutil.AccessDenied())
    script = """
server = listen("127.0.0.1")
announce("127.0.0.1", server.getsockname()[1])
ready()
server.close()
print("head closed", flush=True)
time.sleep(0.5)
fail()
"""
    async with _fake_gym(tmp_path, script, until="head closed") as (env_log, proc, pump):
        with pytest.raises(RuntimeError, match=r"exited early \(rc=3\)[\s\S]*model unreachable"):
            await GymAgentTaskRunner(config=_config())._wait_for_servers(env_log, proc, pump)


@pytest.mark.asyncio
@pytest.mark.parametrize("stalled_probe", [False, True])
async def test_exit_during_the_last_wait_is_not_reported_as_a_timeout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stalled_probe: bool
) -> None:
    from nhx_evals_sdk.agent_eval.runtimes.gym import runtime as gym_runtime

    async def stall(host: str, port: int) -> bool:
        await asyncio.sleep(30)
        return True

    monkeypatch.setattr(gym_runtime, "head_ready", stall)
    script = f"""
server = listen("127.0.0.1")
announce("127.0.0.1", server.getsockname()[1])
{"ready()" if stalled_probe else ""}
print("started", flush=True)
time.sleep(0.5)
fail()
"""
    async with _fake_gym(tmp_path, script, until="started") as (env_log, proc, pump):
        runner = GymAgentTaskRunner(config=_config(startup_timeout_s=1.5))
        with pytest.raises(RuntimeError, match=r"exited early \(rc=3\)[\s\S]*model unreachable"):
            await runner._wait_for_servers(env_log, proc, pump)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("error", "message"),
    [
        (psutil.AccessDenied(), r"inspecting PID \d+ failed \(AccessDenied\)"),
        (psutil.NoSuchProcess(1), r"inspecting PID \d+ failed \(NoSuchProcess\)"),
        (PermissionError(1, "Operation not permitted"), r"inspecting PID \d+ failed \(PermissionError\)"),
        (None, r"not listening on any announced port \(14016\)"),
    ],
    ids=["denied", "missing", "sandboxed", "not-ours"],
)
@pytest.mark.parametrize(("startup_timeout_s", "limit_s"), [(30, 5), (0.2, 0.9)], ids=["grace", "deadline"])
async def test_unidentified_head_fails_soon_and_within_the_startup_timeout(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    error: Exception | None,
    message: str,
    startup_timeout_s: float,
    limit_s: float,
) -> None:
    _stub_listeners(monkeypatch, error=error)
    env_log = tmp_path / "gym_env.log"
    # Garbled, because a blocked lookup falls back to a clean line.
    env_log.write_text(_bind_line("127.0.0.1:14016", prefix="(policy_model) line 34") + _READY)
    proc = await asyncio.create_subprocess_exec("sleep", "30")
    loop = asyncio.get_running_loop()
    started = loop.time()
    try:
        with pytest.raises(RuntimeError, match=message):
            await GymAgentTaskRunner(config=_config(startup_timeout_s=startup_timeout_s))._wait_for_servers(
                env_log, proc, asyncio.create_task(asyncio.sleep(0))
            )
        assert loop.time() - started < limit_s
    finally:
        proc.kill()
        await proc.wait()


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [404, 405])
async def test_head_probe_rejects_gym_without_readyz(monkeypatch: pytest.MonkeyPatch, status: int) -> None:
    transport = httpx.MockTransport(lambda request: httpx.Response(status))
    monkeypatch.setattr(gym_process, "AsyncClient", lambda **kw: httpx.AsyncClient(transport=transport, **kw))
    with pytest.raises(RuntimeError, match="/readyz.*Upgrade NeMo Gym"):
        await gym_process.head_ready("127.0.0.1", 14016)


@pytest.mark.asyncio
async def test_head_probe_is_bounded_by_startup_timeout(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from nhx_evals_sdk.agent_eval.runtimes.gym import runtime as gym_runtime

    async def stalled_probe(host: str, port: int) -> bool:
        await asyncio.sleep(10)
        return True

    monkeypatch.setattr(gym_runtime, "head_ready", stalled_probe)
    env_log = tmp_path / "gym_env.log"
    env_log.write_text(_bind_line("127.0.0.1:14016") + _READY)
    _stub_listeners(monkeypatch, ("127.0.0.1", 14016))
    runner = GymAgentTaskRunner(config=_config(startup_timeout_s=0.1))
    proc = await asyncio.create_subprocess_exec("sleep", "30")
    try:
        with pytest.raises(TimeoutError, match="14016.*readyz"):
            await runner._wait_for_servers(env_log, proc, asyncio.create_task(asyncio.sleep(0)))
    finally:
        proc.terminate()
        await proc.wait()


@pytest.mark.asyncio
async def test_two_step_waits_for_model_readiness_and_collects_on_the_bound_port(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = _config(
        hydra_params={"mcqa": {"port": 8123}, "head_server": {"port": 11000}}, startup_timeout_s=10, shutdown_grace_s=1
    )
    gym = tmp_path / "gym"
    (tmp_path / "python").symlink_to(sys.executable)
    invocations = tmp_path / "invocations.jsonl"
    # A previous startup can leave a complete readiness line without producing any rollouts.
    (tmp_path / "gym_env.log").write_text(_bind_line("127.0.0.1:13131") + _READY)
    responses = iter([httpx.Response(503, json={"status": "starting"}), httpx.Response(200, json={"status": "ok"})])

    def probe(request: httpx.Request) -> httpx.Response:
        with invocations.open("a") as log:
            log.write(json.dumps(str(request.url)) + "\n")
        return next(responses)

    monkeypatch.setattr(
        gym_process, "AsyncClient", lambda **kw: httpx.AsyncClient(transport=httpx.MockTransport(probe), **kw)
    )
    gym.write_text(
        "#!/usr/bin/env python3\n"
        "import json, pathlib, socket, sys, time\n"
        f"with pathlib.Path({str(invocations)!r}).open('a') as log:\n"
        "    log.write(json.dumps(sys.argv[1:]) + '\\n')\n"
        "if sys.argv[1:3] == ['env', 'start']:\n"
        "    head = socket.create_server(('127.0.0.1', 0))\n"
        "    port = head.getsockname()[1]\n"
        f"    pathlib.Path({str(tmp_path / 'port')!r}).write_text(str(port))\n"
        "    print(f'INFO:     Uvicorn running on http://127.0.0.1:{port} (Press CTRL+C to quit)')\n"
        "    print('(mcqa) INFO:     Uvicorn running on http://127.0.0.1:8123 (Press CTRL+C to quit)')\n"
        "    print('All 1 / 1 servers ready! Polling every 60s', flush=True)\n"
        "    time.sleep(60)\n",
        encoding="utf-8",
    )
    gym.chmod(0o755)
    monkeypatch.setenv("PATH", str(tmp_path), prepend=":")

    await GymAgentTaskRunner(config=config)._run_two_step(tmp_path / "in.jsonl", tmp_path / "out.jsonl", tmp_path, {})

    validate, start, first, second, collect = [json.loads(line) for line in invocations.read_text().splitlines()]
    assert not (tmp_path / "gym_verifiers.json").exists()
    port = (tmp_path / "port").read_text()
    assert first == second == f"http://127.0.0.1:{port}/readyz"
    assert validate[:2] == ["env", "validate"]
    assert start[:2] == ["env", "start"]
    assert collect[:3] == ["eval", "run", "--no-serve"]
    assert collect[collect.index("--agent") + 1] == config.agent
    selection = selection_args(config, tmp_path)
    assert validate[2:] == start[2:] == selection
    assert "++server_shutdown_timeout_seconds=0.5" in start
    selection.remove("++head_server.port=11000")
    assert collect[collect.index("--config") :] == [*selection, f"++head_server.port={port}"]


@pytest.mark.asyncio
async def test_collection_uses_the_authored_selection(tmp_path: Path) -> None:
    # Standalone collection composes its own config, even when servers are already running.
    config = GymRuntimeConfig(
        agent="simple_agent",
        agent_config="custom.yaml",
        resources_server="custom_server",
        model_type="custom_model",
        hydra_params={"custom_server": {"port": 8123}},
    )
    runner = GymAgentTaskRunner(config=config)
    gym = _stub_gym(tmp_path, exit_code=0, message="done")
    selection = selection_args(config, tmp_path)

    await runner._collect_rollouts(gym, selection, tmp_path / "in.jsonl", tmp_path / "out.jsonl", tmp_path, {})

    argv = (tmp_path / "argv.txt").read_text().splitlines()
    assert argv[-len(selection) :] == selection
    assert argv[argv.index("--config") + 1] == "custom.yaml"
    assert argv[argv.index("--model-type") + 1] == "custom_model"
    assert argv[argv.index("--resources-server") + 1] == "custom_server"
    assert "++custom_server.port=8123" in argv
    assert "++observability_enabled=true" in argv
    assert f"++model_call_capture_dir={hydra_scalar(str(model_call_capture_dir(tmp_path)))}" in argv
    assert [arg for arg in argv if arg.startswith("hydra.run.dir=")] == [
        f"hydra.run.dir={hydra_scalar(str(tmp_path / 'gym_hydra'))}"
    ]


@pytest.mark.asyncio
async def test_collection_keeps_going_past_a_failed_rollout(tmp_path: Path) -> None:
    # Gym's default raises on the first failed agent `/run` and ends every rollout still in flight. Routed, the
    # failure lands in `<output>_failures.jsonl`, which `trials_from_rollouts` reads as a FAILED trial.
    config = _config(hydra_params={"mcqa": {"port": 8123}})
    gym = _stub_gym(tmp_path, exit_code=0, message="done")
    selection = selection_args(config, tmp_path)

    await GymAgentTaskRunner(config=config)._collect_rollouts(
        gym, selection, tmp_path / "in.jsonl", tmp_path / "out.jsonl", tmp_path, {}
    )

    argv = (tmp_path / "argv.txt").read_text().splitlines()
    assert "++route_failures_to_sidecar=true" in argv
    # Ahead of the selection, so a `hydra_params` override of it would still win.
    assert argv.index("++route_failures_to_sidecar=true") < len(argv) - len(selection)


def test_leftover_captures_refuse_a_second_run_into_the_same_dir(tmp_path: Path) -> None:
    # The sandboxed runner writes captures *before* `rollouts.jsonl`, so a run that died in between
    # leaves them with no file above to catch it. Capture names repeat across runs of one dataset,
    # so without this the next run attaches a previous run's timing to its own trials.
    captures = model_call_capture_dir(tmp_path)
    captures.mkdir(parents=True)
    (captures / "0-0.capture.jsonl").write_text('{"model_call_id": "old"}\n', encoding="utf-8")

    with pytest.raises(FileExistsError, match="already holds Gym rollout output"):
        ensure_fresh_output(tmp_path / "rollouts.jsonl")


def test_an_empty_capture_directory_does_not_refuse_a_run(tmp_path: Path) -> None:
    # The host creates the directory whether or not Gym writes into it, so its mere existence is
    # not evidence of a previous run.
    model_call_capture_dir(tmp_path).mkdir(parents=True)

    ensure_fresh_output(tmp_path / "rollouts.jsonl")


def test_a_reused_runner_resolves_current_secret_on_each_run(monkeypatch: pytest.MonkeyPatch) -> None:
    """A rotated or removed secret cannot retain a value from a prior run."""
    from nhx_evals_sdk.agent_eval.runtimes.gym import runtime as gym_runtime

    monkeypatch.setattr(gym_runtime, "gym_executable", lambda: "gym")
    monkeypatch.setenv("NVIDIA_API_KEY", "first")
    runner = GymAgentTaskRunner(config=_config(env_secrets={"GYM_MODEL_KEY": SecretRef("nvidia-api-key")}))
    tasks = discover_gym_tasks(EXAMPLE)[:1]
    observed: list[str] = []

    async def capture_env(gym, selection, subprocess_env, work_dir):
        observed.append(subprocess_env["GYM_MODEL_KEY"])
        raise RuntimeError("stop before start")

    monkeypatch.setattr(runner, "_validate_config", capture_env)
    for value in ("first", "second"):
        monkeypatch.setenv("NVIDIA_API_KEY", value)
        with pytest.raises(RuntimeError, match="stop before start"):
            asyncio.run(runner.run_tasks(tasks))
    assert observed == ["first", "second"]
    monkeypatch.delenv("NVIDIA_API_KEY")
    with pytest.raises(ValueError, match="nvidia-api-key"):
        asyncio.run(runner.run_tasks(tasks))
    assert observed == ["first", "second"]


def test_workspace_secret_prefers_prefixed_variable_then_bare_fallback(monkeypatch: pytest.MonkeyPatch) -> None:
    from nhx_evals_sdk.agent_eval.runtimes.gym import runtime as gym_runtime

    monkeypatch.setattr(gym_runtime, "gym_executable", lambda: "gym")
    monkeypatch.setenv("MY_WORKSPACE_PROBE_API_KEY", "workspace-value")
    monkeypatch.setenv("PROBE_API_KEY", "bare-value")
    runner = GymAgentTaskRunner(config=_config(env_secrets={"GYM_MODEL_KEY": SecretRef("my-workspace/probe-api-key")}))
    observed: list[str] = []

    async def capture_env(gym, selection, subprocess_env, work_dir):
        observed.append(subprocess_env["GYM_MODEL_KEY"])
        raise RuntimeError("stop before start")

    monkeypatch.setattr(runner, "_validate_config", capture_env)
    tasks = discover_gym_tasks(EXAMPLE)[:1]
    with pytest.raises(RuntimeError, match="stop before start"):
        asyncio.run(runner.run_tasks(tasks))
    monkeypatch.delenv("MY_WORKSPACE_PROBE_API_KEY")
    with pytest.raises(RuntimeError, match="stop before start"):
        asyncio.run(runner.run_tasks(tasks))
    assert observed == ["workspace-value", "bare-value"]


def test_gym_servers_get_an_output_dir_inside_the_run_work_dir(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    from nhx_evals_sdk.agent_eval.runtimes.gym import runtime as gym_runtime
    from nhx_evals_sdk.agent_eval.tasks import AgentEvalRunConfig

    monkeypatch.setattr(gym_runtime, "gym_executable", lambda: "gym")
    runner = GymAgentTaskRunner(config=_config(env_vars={gym_runtime.OUTPUT_DIR_ENV: "/elsewhere"}))
    observed: list[str] = []

    async def capture_env(gym, selection, subprocess_env, work_dir):
        observed.append(subprocess_env[gym_runtime.OUTPUT_DIR_ENV])
        raise RuntimeError("stop before start")

    monkeypatch.setattr(runner, "_validate_config", capture_env)
    monkeypatch.chdir(tmp_path)
    tasks = discover_gym_tasks(EXAMPLE)[:1]
    with pytest.raises(RuntimeError, match="stop before start"):
        asyncio.run(runner.run_tasks(tasks, AgentEvalRunConfig(work_dir=Path("run"))))

    expected = tmp_path.resolve() / "run" / "gym_run" / gym_runtime.OUTPUT_SUBDIR
    assert observed == [str(expected)]
    assert expected.is_dir()

    (expected / "video.mp4").write_text("from a failed run")
    with pytest.raises(FileExistsError, match="already holds Gym output"):
        asyncio.run(runner.run_tasks(tasks, AgentEvalRunConfig(work_dir=Path("run"))))

    linked = tmp_path / "linked" / "gym_run"
    linked.mkdir(parents=True)
    (tmp_path / "elsewhere").mkdir()
    (linked / gym_runtime.OUTPUT_SUBDIR).symlink_to(tmp_path / "elsewhere", target_is_directory=True)
    with pytest.raises(FileExistsError, match="is a symlink"):
        asyncio.run(runner.run_tasks(tasks, AgentEvalRunConfig(work_dir=Path("linked"))))
    assert observed == [str(expected)]


def test_custom_secret_resolver_supplies_gym_subprocess(monkeypatch: pytest.MonkeyPatch) -> None:
    from nhx_evals_sdk.agent_eval.runtimes.gym import runtime as gym_runtime

    class Resolver:
        def env_var_for(self, secret_ref: SecretRef, env_name: str) -> str:
            return "CUSTOM_SRC"

    monkeypatch.setenv("CUSTOM_SRC", "custom-value")
    runner = GymAgentTaskRunner(
        config=_config(env_secrets={"GYM_MODEL_KEY": SecretRef("key")}), secret_resolver=Resolver()
    )
    monkeypatch.setattr(gym_runtime, "gym_executable", lambda: "gym")

    async def capture_env(gym, selection, subprocess_env, work_dir):
        assert subprocess_env["GYM_MODEL_KEY"] == "custom-value"
        raise RuntimeError("stop before start")

    monkeypatch.setattr(runner, "_validate_config", capture_env)
    with pytest.raises(RuntimeError, match="stop before start"):
        asyncio.run(runner.run_tasks(discover_gym_tasks(EXAMPLE)[:1]))


def test_value_only_resolver_is_refused_at_construction() -> None:
    class ValueOnlyResolver:
        async def resolve_secret(self, secret_ref: SecretRef) -> str | None:
            return "value"

    value_only: Any = ValueOnlyResolver()
    config = _config(env_secrets={"GYM_MODEL_KEY": SecretRef("key")})

    with pytest.raises(TypeError, match="ValueOnlyResolver can't name an env var.*Gym env_secrets"):
        GymAgentTaskRunner(config=config, secret_resolver=value_only)
    # Without env_secrets the resolver is never consulted.
    GymAgentTaskRunner(config=_config(), secret_resolver=value_only)


def test_runner_info_records_secret_references_without_values() -> None:
    runner = GymAgentTaskRunner(config=_config(env_secrets={"GYM_MODEL_KEY": SecretRef("ws/key")}))
    assert runner.runner_info().config["env_secrets"] == {"GYM_MODEL_KEY": "ws/key"}


def test_runner_info_names_the_gym_commit_of_the_latest_run(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    from nhx_evals_sdk.agent_eval.runtimes.gym import runtime as gym_runtime

    runner = GymAgentTaskRunner(config=_config())
    assert "gym_revision" not in runner.runner_info().config

    async def stop(gym, selection, subprocess_env, work_dir):
        raise RuntimeError("stop before start")

    monkeypatch.setattr(runner, "_validate_config", stop)
    tasks = discover_gym_tasks(EXAMPLE)[:1]
    # The second Gym comes from PyPI and has no commit, so the first one's must not stay on the runner.
    for name, direct_url, expected in (("git", _git_install("a" * 40), "a" * 40), ("pypi", None, None)):
        gym = _gym_environment(tmp_path / name, direct_url)
        monkeypatch.setattr(gym_runtime, "gym_executable", lambda gym=gym: str(gym))
        with pytest.raises(RuntimeError, match="stop before start"):
            asyncio.run(runner.run_tasks(tasks))
        assert runner.runner_info().config.get("gym_revision") == expected


def test_a_secret_that_does_not_resolve_stops_the_run(monkeypatch: pytest.MonkeyPatch) -> None:
    # Unguarded, Gym still starts and scores a run made against whatever credential was lying around.
    monkeypatch.delenv("GYM_MISSING_KEY", raising=False)
    monkeypatch.delenv("gym-missing-key", raising=False)
    runner = GymAgentTaskRunner(config=_config(env_secrets={"GYM_MODEL_KEY": SecretRef("gym-missing-key")}))

    with pytest.raises(ValueError, match="gym-missing-key"):
        asyncio.run(runner.run_tasks([]))


def test_naming_a_variable_both_ways_is_refused_rather_than_layered() -> None:
    """Which value Gym got would otherwise depend on layering order, not on what the caller asked."""
    with pytest.raises(ValidationError, match="GYM_MODEL_KEY"):
        _config(env_vars={"GYM_MODEL_KEY": "plaintext"}, env_secrets={"GYM_MODEL_KEY": SecretRef("nvidia-api-key")})


def test_gym_config_validation_error_does_not_echo_rejected_secret() -> None:
    """Reject an inline secret collision without printing the credential in the input mapping."""
    with pytest.raises(ValidationError, match="env_vars and env_secrets") as excinfo:
        GymRuntimeConfig.model_validate(
            {
                "agent": "simple_agent",
                "agent_config": "config.yaml",
                "resources_server": "mcqa",
                "env_secrets": {"KEY": "ws/key"},
                "env_vars": {"KEY": "LEAKME"},
            }
        )
    assert "LEAKME" not in str(excinfo.value)


@pytest.mark.parametrize(
    "inputs,metadata", [({}, {}), ({"gym_row": {}}, {"gym_row_extras": []}), ({"gym_row": {}}, {"gym_row_extras": {}})]
)
def test_named_gym_row_validator_matches_materialization(inputs, metadata) -> None:
    """Both entry points accept and reject the same row with identical errors."""
    from nhx_evals_sdk.agent_eval.runtimes.gym.dataset import gym_task_row, validate_gym_task_row

    try:
        gym_task_row(task_id="task", inputs=inputs, metadata=metadata)
    except ValueError as error:
        with pytest.raises(ValueError) as caught:
            validate_gym_task_row(task_id="task", inputs=inputs, metadata=metadata)
        assert str(caught.value) == str(error)
    else:
        assert validate_gym_task_row(task_id="task", inputs=inputs, metadata=metadata) is None


@pytest.mark.parametrize("sandboxed", [False, True])
@pytest.mark.parametrize("run_id", [None, "persisted-run"])
def test_trace_identity_uses_one_run_id_per_runtime_invocation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, sandboxed: bool, run_id: str | None
) -> None:
    from nhx_evals_sdk.agent_eval.runtimes.gym.sandboxed import (
        SandboxedGymAgentTaskRunner,
        SandboxedGymRuntimeConfig,
    )
    from nhx_evals_sdk.agent_eval.tasks import AgentEvalRunConfig

    tasks = discover_gym_tasks(EXAMPLE)[:2]

    def records():
        return [
            {NG_TASK_INDEX: index, NG_ROLLOUT_INDEX: 0, "reward": 1.0, "response": {"output_text": "answer"}}
            for index in range(len(tasks))
        ]

    if sandboxed:

        async def collect(examples):
            return records()

        runner = SandboxedGymAgentTaskRunner(
            config=SandboxedGymRuntimeConfig(rollout_url="http://unused.example/rollouts/run"), collect=collect
        )
    else:
        runner = GymAgentTaskRunner(config=_config())

        async def collect_cli(input_path, rollouts_path, work_dir, resolved_env):
            rollouts_path.write_text("\n".join(map(json.dumps, records())) + "\n", encoding="utf-8")

        monkeypatch.setattr(runner, "_run_two_step", collect_cli)

    runs = [
        asyncio.run(runner.run_tasks(tasks, AgentEvalRunConfig(run_id=run_id, work_dir=tmp_path / str(index))))
        for index in range(2)
    ]
    identities = [{trial.metadata["gym_run_id"] for trial in trials} for trials in runs]
    assert all(len(identity) == 1 for identity in identities)
    assert [trial.id for trial in runs[0]] == [trial.id for trial in runs[1]]
    traces = []
    for trials in runs:
        evidence = trials[0].evidence
        assert evidence is not None
        traces.append(evidence.require("trace").data)
    if run_id is None:
        assert identities[0].isdisjoint(identities[1])
        assert traces[0] != traces[1]
    else:
        assert identities == [{run_id}, {run_id}]
        assert traces[0] == traces[1]


def test_materialization_preserves_only_gym_inputs_in_reserved_namespaces(tmp_path, caplog):
    inputs = {"_ng_model_sampling": {"temperature": 0}, "_ng_skip_token_capture": True, "_ng_taskset": "example"}
    row = {
        "responses_create_params": {"input": "question"},
        **inputs,
        "_ng_rollout_id": "1-0",
        "_ng_omitted": True,
        "_ng_failure_counts_as_zero": True,
        "_ng_attempt_index": 3,
        "_nhx_model_calls": [{"fake": True}],
    }
    tasks = discover_gym_tasks(_write_rows(tmp_path / "input.jsonl", json.dumps(row)))
    dest = tmp_path / "materialized.jsonl"
    materialize_dataset(tasks, dest)
    assert _rows(dest) == [{"responses_create_params": row["responses_create_params"], **inputs, NG_TASK_INDEX: 0}]
    assert not caplog.messages


def test_materialization_warns_once_for_unknown_reserved_fields_without_logging_values(tmp_path, caplog):
    rows = [
        {"responses_create_params": {"input": "one"}, "_ng_new": "private", "_nhx_unknown": "sensitive"},
        {"responses_create_params": {"input": "two"}, "_ng_new": "private"},
    ]
    tasks = discover_gym_tasks(_write_rows(tmp_path / "input.jsonl", *map(json.dumps, rows)))
    dest = tmp_path / "materialized.jsonl"
    materialize_dataset(tasks, dest)

    (warning,) = caplog.records
    assert warning.levelno == logging.WARNING
    assert warning.message.count("_ng_new") == warning.message.count("_nhx_unknown") == 1
    assert "private" not in warning.message and "sensitive" not in warning.message
    assert _rows(dest) == [
        {"responses_create_params": row["responses_create_params"], NG_TASK_INDEX: i} for i, row in enumerate(rows)
    ]
