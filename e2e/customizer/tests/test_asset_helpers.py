# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Unit tests for customizer E2E asset helpers (no platform required)."""

import ast
import importlib.util
import json
import subprocess
import threading
from collections.abc import Iterator
from pathlib import Path
from typing import cast
from unittest.mock import MagicMock, patch

import httpx
import pytest
from filelock import FileLock, Timeout
from nemo_helix_plugin.client.errors import NotFoundError
from nhx_evals_sdk.metrics.number_check import _parse_number_answer

from e2e.customizer import customizer_jobs, mine_embedding_data, stage_assets
from e2e.customizer.assets_manifest import load, local_only_formats, repo_root, select
from e2e.customizer.customizer_eval import assert_chat_row
from e2e.customizer.generate_customizer_data import convert_gsm8k_to_chat
from e2e.customizer.generate_grpo_assets import (
    ADAPTER_ENV_FORMAT,
    ADAPTER_SMOKE_FORMAT,
    ENV_FORMAT,
    GYM_SUBMODULE,
    NATIVE_ENV_FORMAT,
    NATIVE_REF_ENV_FORMAT,
    _bake_default,
    _prepare_image_gym,
)
from e2e.customizer.mine_embedding_data import _download_resumable, _write_subsampled, _write_training_sample

_PAYLOAD = bytes(range(256)) * 40  # 10,240 bytes


def test_vllm_deployment_uses_qualified_model_entity_id() -> None:
    """The config identity must match vLLM's namespace/name discovery identity."""
    client = MagicMock()
    with (
        patch.object(customizer_jobs.ModelsClient, "from_client") as from_client,
        patch.object(customizer_jobs, "wait_until_routable"),
    ):
        customizer_jobs.deploy_vllm_model(client, "e2e-ws", "base-model")

    request = from_client.return_value.create_deployment_config.call_args.kwargs["body"]
    assert request.model_entity_id == "e2e-ws/base-model"
    assert request.model_spec.model_namespace == "e2e-ws"
    assert request.model_spec.model_name == "base-model"


class _DroppingStream(httpx.SyncByteStream):
    """Yields part of a body, then fails the way a dropped port-forward does."""

    def __init__(self, data: bytes, drop_after: int) -> None:
        self._data, self._drop_after = data, drop_after

    def __iter__(self) -> Iterator[bytes]:
        yield self._data[: self._drop_after]
        raise httpx.RemoteProtocolError("Server disconnected without sending a response.")


def _ranged_server(*, drop_first_chunk_after: int | None = None, honor_range: bool = True):
    """Serve ``_PAYLOAD`` like the Files API: a range past the end gets 416, not a shorter body."""
    requests: list[str] = []

    def handle(request: httpx.Request) -> httpx.Response:
        requests.append(request.headers["Range"])
        if not honor_range:
            return httpx.Response(200, content=_PAYLOAD)
        start, end = (int(part) for part in request.headers["Range"].removeprefix("bytes=").split("-"))
        if end >= len(_PAYLOAD):
            return httpx.Response(416, headers={"Content-Range": f"bytes */{len(_PAYLOAD)}"})
        body = _PAYLOAD[start : end + 1]
        headers = {"Content-Range": f"bytes {start}-{end}/{len(_PAYLOAD)}"}
        if drop_first_chunk_after is not None and len(requests) == 1:
            return httpx.Response(206, headers=headers, stream=_DroppingStream(body, drop_first_chunk_after))
        return httpx.Response(206, headers=headers, content=body)

    return httpx.MockTransport(handle), requests


@pytest.fixture
def no_retry_sleep(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(mine_embedding_data, "sleep", lambda _seconds: None)


def test_download_resumable_keeps_ranges_inside_the_file(tmp_path: Path) -> None:
    transport, requests = _ranged_server()
    dest = tmp_path / "queries.jsonl"

    _download_resumable("http://files/x", dest, len(_PAYLOAD), headers={}, chunk_bytes=4096, transport=transport)

    assert dest.read_bytes() == _PAYLOAD
    assert requests == ["bytes=0-4095", "bytes=4096-8191", "bytes=8192-10239"]


def test_download_resumable_downloads_a_file_smaller_than_a_chunk(tmp_path: Path) -> None:
    transport, requests = _ranged_server()
    dest = tmp_path / "test.tsv"

    _download_resumable("http://files/x", dest, len(_PAYLOAD), headers={}, transport=transport)

    assert dest.read_bytes() == _PAYLOAD
    assert requests == [f"bytes=0-{len(_PAYLOAD) - 1}"]


def test_download_resumable_resumes_a_dropped_range(tmp_path: Path, no_retry_sleep: None) -> None:
    transport, requests = _ranged_server(drop_first_chunk_after=1000)
    dest = tmp_path / "training.jsonl"

    _download_resumable("http://files/x", dest, len(_PAYLOAD), headers={}, chunk_bytes=4096, transport=transport)

    assert dest.read_bytes() == _PAYLOAD
    assert requests[:2] == ["bytes=0-4095", "bytes=1000-5095"]


def test_download_resumable_continues_a_partial_file(tmp_path: Path) -> None:
    transport, requests = _ranged_server()
    dest = tmp_path / "training.jsonl"
    dest.write_bytes(_PAYLOAD[:3000])

    _download_resumable("http://files/x", dest, len(_PAYLOAD), headers={}, chunk_bytes=4096, transport=transport)

    assert dest.read_bytes() == _PAYLOAD
    assert requests[0] == "bytes=3000-7095"


def test_download_resumable_restarts_when_range_is_ignored(tmp_path: Path) -> None:
    transport, _ = _ranged_server(honor_range=False)
    dest = tmp_path / "training.jsonl"
    dest.write_bytes(b"stale partial download")

    _download_resumable("http://files/x", dest, len(_PAYLOAD), headers={}, chunk_bytes=4096, transport=transport)

    assert dest.read_bytes() == _PAYLOAD


def test_download_resumable_fails_instead_of_stopping_short(tmp_path: Path, no_retry_sleep: None) -> None:
    def always_unsatisfiable(request: httpx.Request) -> httpx.Response:
        return httpx.Response(416)

    transport = httpx.MockTransport(always_unsatisfiable)
    with pytest.raises(SystemExit, match="Gave up"):
        _download_resumable("http://files/x", tmp_path / "x", len(_PAYLOAD), headers={}, transport=transport)


def test_write_subsampled_fails_without_eval_queries(tmp_path: Path) -> None:
    src = tmp_path / "src"
    _write_beir(src)
    (src / "eval_beir" / "qrels" / "test.tsv").write_text("\n")

    with pytest.raises(SystemExit, match="No eval queries"):
        _write_subsampled(src, tmp_path / "dst", max_train_rows=None, max_eval_queries=None, seed=42)


def _unpublished_manifest(output_dir: Path) -> dict:
    """The real manifest with the NVDocs dataset marked unpublished and read from ``output_dir``."""
    manifest = load()
    manifest["generation"]["output_dir"] = str(output_dir)
    manifest["datasets"]["nvdocs_retrieval"]["s3_published"] = False
    return manifest


def test_fixtures_only_stage_assets_the_manifest_publishes() -> None:
    """Every format the fixtures sync is either uploaded by ``publish_assets_to_s3.sh`` or built locally."""
    tree = ast.parse((Path(__file__).parent / "conftest.py").read_text())
    synced: dict[str, set[str]] = {"sync_dataset_format": set(), "sync_model": set()}
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr in synced:
            prefix = node.args[0]
            assert isinstance(prefix, ast.Constant) and isinstance(prefix.value, str)
            synced[node.func.attr].add(prefix.value)
    manifest = load()

    published_formats = {
        name
        for dataset in manifest["datasets"].values()
        if dataset.get("s3_published", True)
        for name in dataset["outputs"]
    }
    published_models = {model["s3_folder"] for model in manifest["models"]}
    assert synced["sync_dataset_format"] and synced["sync_dataset_format"] <= (
        published_formats | local_only_formats(manifest)
    )
    assert synced["sync_model"] and synced["sync_model"] <= published_models


@pytest.mark.parametrize(
    ("names", "datasets", "models"),
    [
        ("", None, None),  # empty selects everything
        ("gsm8k, qwen3-0.6b-base", ["gsm8k"], ["qwen3-0.6b-base"]),
        ("qwen3-0.6b-base", [], ["qwen3-0.6b-base"]),
    ],
)
def test_publish_selection(names: str, datasets: list[str] | None, models: list[str] | None) -> None:
    manifest = load()
    selected_datasets, selected_models = select(names, manifest)
    assert selected_datasets == (list(manifest["datasets"]) if datasets is None else datasets)
    folders = [model["s3_folder"] for model in selected_models]
    assert folders == ([model["s3_folder"] for model in manifest["models"]] if models is None else models)


@pytest.mark.parametrize(
    ("names", "error"),
    [
        ("gsm8kk,qwen3-0.6b-base", "gsm8kk"),  # a typo
        (",", "names no dataset or model"),  # the publisher would take it for a selection
        ("  ", "names no dataset or model"),
        ("gsm8k,deepscaler_adapter_env", "s3_published: false"),  # stays local
    ],
)
def test_publish_selection_rejects_what_it_cannot_publish(names: str, error: str) -> None:
    with pytest.raises(ValueError, match=error):
        select(names)


def test_gsm8k_chat_row_ends_with_the_number_the_metric_compares() -> None:
    row = convert_gsm8k_to_chat(
        {
            "question": "Natalia sold 48 clips in April and half as many in May. How many in total?",
            "answer": "In May she sold 48/2 = <<48/2=24>>24 clips.\nIn total 48+24 = <<48+24=72>>72.\n#### 1,072",
        }
    )
    assert [m["role"] for m in row["messages"]] == ["system", "user", "assistant"]
    answer = row["messages"][-1]["content"]
    assert answer == "In May she sold 48/2 = 24 clips.\nIn total 48+24 = 72.\n#### 1072"
    assert _parse_number_answer(answer) == 1072
    assert_chat_row(row)


def test_prefetch_covers_every_fixture_that_syncs_from_s3() -> None:
    tree = ast.parse((Path(__file__).parent / "conftest.py").read_text())
    syncing = {
        node.name
        for node in tree.body
        if isinstance(node, ast.FunctionDef)
        and any(
            isinstance(call, ast.Call)
            and isinstance(call.func, ast.Attribute)
            and call.func.attr in {"sync_dataset_format", "sync_model"}
            for call in ast.walk(node)
        )
    }
    prefetched = next(
        ast.literal_eval(node.value)
        for node in tree.body
        if isinstance(node, ast.Assign) and any(getattr(t, "id", None) == "S3_ASSET_FIXTURES" for t in node.targets)
    )

    assert syncing == set(prefetched)


def test_fixtures_to_prefetch_skips_tests_that_will_not_run() -> None:
    class _Item:
        def __init__(self, fixturenames: list[str], *marks: pytest.MarkDecorator) -> None:
            self.fixturenames = fixturenames
            self._marks = [mark.mark for mark in marks]

        def iter_markers(self, name: str) -> Iterator[pytest.Mark]:
            return (mark for mark in self._marks if mark.name == name)

    items = [
        _Item(["client", "customizer_asset_cache", "embed_model_cache"]),
        _Item(["grpo_math_env_cache", "customizer_asset_cache"], pytest.mark.skip(reason="disabled")),
        _Item(["nemotron_lightning_model_cache"], pytest.mark.skipif(True, reason="no H100")),
        _Item(["grpo_math_smoke_cache"], pytest.mark.skipif(False, reason="runs")),
        _Item(["client"]),
    ]
    assets = (
        "customizer_asset_cache",
        "embed_model_cache",
        "grpo_math_env_cache",
        "nemotron_lightning_model_cache",
        "grpo_math_smoke_cache",
    )

    assert stage_assets.fixtures_to_prefetch(cast(list[pytest.Item], items), assets) == {
        "customizer_asset_cache",
        "embed_model_cache",
        "grpo_math_smoke_cache",
    }


def test_local_only_formats_lists_unpublished_datasets(tmp_path: Path) -> None:
    assert local_only_formats(_unpublished_manifest(tmp_path)) == {
        "embedding_nvdocs",
        "embedding_nvdocs_smoke",
        *GRPO_BUILT_FORMATS,
    }


# CI builds these from the platform checkout so they match the image's NeMo-RL pin.
GRPO_BUILT_FORMATS = {
    "grpo_math_env",
    "grpo_math_env_native",
    "grpo_math_env_native_ref",
    "grpo_deepscaler_env",
    "grpo_deepscaler_smoke",
}


def test_grpo_envs_are_built_locally_not_synced_from_s3() -> None:
    assert GRPO_BUILT_FORMATS <= local_only_formats(load())


@pytest.mark.parametrize("reuse_checkout", [False, True])
def test_grpo_build_uses_image_patch_without_changing_reused_checkout(tmp_path: Path, reuse_checkout: bool) -> None:
    build = tmp_path / "build"
    source = tmp_path / "local" if reuse_checkout else build
    agent_lock = Path(GYM_SUBMODULE) / "responses_api_agents/verifiers_agent/uv.lock"
    (source / agent_lock).parent.mkdir(parents=True)
    (source / agent_lock).write_text("git pin\n")
    patch_file = tmp_path / "docker/rl/patches/nemo-rl-verifiers-pin.patch"
    patch_file.parent.mkdir(parents=True)
    patch_file.write_text(f"--- a/{agent_lock}\n+++ b/{agent_lock}\n@@ -1 +1 @@\n-git pin\n+registry pin\n")

    gym = _prepare_image_gym(tmp_path, source, build)

    assert (gym / "responses_api_agents/verifiers_agent/uv.lock").read_text() == "registry pin\n"
    if reuse_checkout:
        assert (source / agent_lock).read_text() == "git pin\n"


def test_generator_writes_every_built_grpo_format() -> None:
    written = {ENV_FORMAT, NATIVE_ENV_FORMAT, NATIVE_REF_ENV_FORMAT, ADAPTER_ENV_FORMAT, ADAPTER_SMOKE_FORMAT}
    assert written == GRPO_BUILT_FORMATS


def test_dapo_rows_ask_for_the_boxed_answer_math_with_judge_grades() -> None:
    """math_with_judge scores a response without a \\boxed{} answer 0, so no row may ask for "Answer:"."""
    spec = importlib.util.spec_from_file_location(
        "prepare_math_with_judge", repo_root() / "scripts/grpo-examples/prepare_math_with_judge.py"
    )
    assert spec is not None and spec.loader is not None
    prepare = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(prepare)
    dapo_prompt = (
        "Solve the following math problem step by step. The last line of your response should be of the form "
        "Answer: $Answer (without quotes) where $Answer is the answer to the problem.\n\n"
        "What is $1 + 1$?\n\n"
        'Remember to put your answer on its own line after "Answer:".'
    )

    row = prepare._boxed_row(prepare._dapo_problem(dapo_prompt), "2")

    system, user = row["responses_create_params"]["input"]
    assert "\\boxed{}" in system["content"]
    assert user == {"role": "user", "content": "What is $1 + 1$?"}
    assert row["question"] == "What is $1 + 1$?" and row["expected_answer"] == "2"
    with pytest.raises(ValueError, match="expected wrapper"):
        prepare._dapo_problem("What is $1 + 1$?")


def test_missing_built_env_names_its_generator(tmp_path: Path) -> None:
    with pytest.raises(pytest.fail.Exception, match=r"generate_grpo_assets\.py --env-only"):
        stage_assets.sync_dataset_format("grpo_math_env", manifest=_unpublished_manifest(tmp_path))


def test_sync_dataset_format_reads_unpublished_dataset_locally(tmp_path: Path) -> None:
    local_dir = tmp_path / "embedding_nvdocs"
    local_dir.mkdir()
    (local_dir / "training.jsonl").write_text("{}\n")

    assert stage_assets.sync_dataset_format("embedding_nvdocs", manifest=_unpublished_manifest(tmp_path)) == local_dir


def test_aws_sync_reuses_populated_cache_only_when_opted_in(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    staged = tmp_path / "datasets" / "chat_format"
    staged.mkdir(parents=True)
    (staged / "training.jsonl").write_text("{}\n")
    s3_uri = "s3://bucket/datasets/chat_format/"

    monkeypatch.delenv("E2E_ASSETS_REUSE_LOCAL", raising=False)
    with patch.object(stage_assets.subprocess, "run") as run:
        run.side_effect = subprocess.CalledProcessError(255, "aws")
        with pytest.raises(pytest.fail.Exception, match="S3 sync failed"):
            stage_assets._aws_sync(s3_uri, staged)
    assert run.called

    monkeypatch.setenv("E2E_ASSETS_REUSE_LOCAL", "1")
    with patch.object(stage_assets.subprocess, "run") as run:
        stage_assets._aws_sync(s3_uri, staged)
    run.assert_not_called()


@pytest.mark.parametrize("reuse_local", [False, True])
def test_aws_sync_holds_the_cache_lock_while_syncing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, reuse_local: bool
) -> None:
    """Parallel workers share the cache, so a second sync of the same directory waits for the first, and a worker
    that may reuse the cache decides it under the same lock, never while another worker is mid-sync."""
    staged = tmp_path / "datasets" / "chat_format"
    if reuse_local:
        monkeypatch.setenv("E2E_ASSETS_REUSE_LOCAL", "1")
    else:
        monkeypatch.delenv("E2E_ASSETS_REUSE_LOCAL", raising=False)
    lock_path = tmp_path / "datasets" / ".chat_format.lock"
    blocked: list[bool] = []

    def other_worker_is_blocked(*args: object, **kwargs: object) -> bool:
        def try_lock() -> None:
            try:
                FileLock(lock_path).acquire(timeout=0)
                blocked.append(False)
            except Timeout:
                blocked.append(True)

        other_worker = threading.Thread(target=try_lock)
        other_worker.start()
        other_worker.join()
        return True

    with patch.object(stage_assets.subprocess, "run", side_effect=other_worker_is_blocked) as run:
        stage_assets._aws_sync("s3://bucket/datasets/chat_format/", staged, ready=other_worker_is_blocked)
    # With E2E_ASSETS_REUSE_LOCAL=1 the readiness check runs (under the lock) and the sync is skipped.
    assert blocked == [True]
    assert run.called is not reuse_local


def test_reuse_local_skips_only_a_complete_model_snapshot(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("E2E_ASSETS_CACHE_DIR", str(tmp_path))
    monkeypatch.setenv("E2E_ASSETS_REUSE_LOCAL", "1")
    snapshot = tmp_path / "models" / "qwen3-0.6b"
    snapshot.mkdir(parents=True)
    (snapshot / "config.json").write_text("{}\n")
    manifest = {"s3": {"bucket": "bucket"}, "models": []}

    with patch.object(stage_assets.subprocess, "run", return_value=subprocess.CompletedProcess([], 0)) as run:
        stage_assets.sync_model("qwen3-0.6b", manifest=manifest)
    run.assert_called_once()
    (snapshot / "model.safetensors").write_bytes(b"weights")
    with patch.object(stage_assets.subprocess, "run", return_value=subprocess.CompletedProcess([], 0)) as run:
        stage_assets.sync_model("qwen3-0.6b", manifest=manifest)
    run.assert_called_once()  # weights without a tokenizer still sync
    (snapshot / "tokenizer.json").write_text("{}\n")
    with patch.object(stage_assets.subprocess, "run") as run:
        stage_assets.sync_model("qwen3-0.6b", manifest=manifest)
    run.assert_not_called()

    (snapshot / "model.safetensors.index.json").write_text(
        json.dumps({"weight_map": {"a": "model-00001-of-00002.safetensors", "b": "model-00002-of-00002.safetensors"}})
    )
    (snapshot / "model-00001-of-00002.safetensors").write_bytes(b"a")
    with patch.object(stage_assets.subprocess, "run", return_value=subprocess.CompletedProcess([], 0)) as run:
        stage_assets.sync_model("qwen3-0.6b", manifest=manifest)
    run.assert_called_once()
    (snapshot / "model-00002-of-00002.safetensors").write_bytes(b"b")
    with patch.object(stage_assets.subprocess, "run") as run:
        stage_assets.sync_model("qwen3-0.6b", manifest=manifest)
    run.assert_not_called()


@pytest.mark.parametrize("reuse", ["1", None])
def test_malformed_weight_map_syncs_with_or_without_reuse(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, reuse: str | None
) -> None:
    monkeypatch.setenv("E2E_ASSETS_CACHE_DIR", str(tmp_path))
    if reuse:
        monkeypatch.setenv("E2E_ASSETS_REUSE_LOCAL", reuse)
    else:
        monkeypatch.delenv("E2E_ASSETS_REUSE_LOCAL", raising=False)
    snapshot = tmp_path / "models" / "qwen3-0.6b"
    snapshot.mkdir(parents=True)
    (snapshot / "config.json").write_text("{}\n")
    (snapshot / "tokenizer.json").write_text("{}\n")
    (snapshot / "model.safetensors.index.json").write_text(json.dumps({"weight_map": {"a": ["x.safetensors"]}}))

    with patch.object(stage_assets.subprocess, "run", return_value=subprocess.CompletedProcess([], 0)) as run:
        stage_assets.sync_model("qwen3-0.6b", manifest={"s3": {"bucket": "bucket"}, "models": []})
    run.assert_called_once()


def test_sync_dataset_format_fails_when_unpublished_dataset_missing(tmp_path: Path) -> None:
    with pytest.raises(pytest.fail.Exception, match="not published to S3 yet"):
        stage_assets.sync_dataset_format("embedding_nvdocs", manifest=_unpublished_manifest(tmp_path))


def test_head_jsonl_keeps_first_non_empty_rows(tmp_path: Path) -> None:
    source = tmp_path / "training.jsonl"
    source.write_text('{"i": 0}\n\n{"i": 1}\n{"i": 2}\n{"i": 3}')

    dest = stage_assets._head_jsonl(source, tmp_path / "out" / "training.jsonl", max_rows=2)

    assert dest.read_text() == '{"i": 0}\n{"i": 1}\n'


def test_bake_default_reads_variable_default() -> None:
    bake = (
        'variable "NEMO_RL_REPO" {\n  default = "https://github.com/example/RL.git"\n}\n'
        'variable "NEMO_RL_REF" {\n  default = "abc123" # pinned commit\n}\n'
    )

    assert _bake_default(bake, "NEMO_RL_REPO") == "https://github.com/example/RL.git"
    assert _bake_default(bake, "NEMO_RL_REF") == "abc123"
    with pytest.raises(SystemExit, match="NEMO_GYM_REF"):
        _bake_default(bake, "NEMO_GYM_REF")


def test_write_training_sample_caps_rows(tmp_path: Path) -> None:
    source = tmp_path / "training.jsonl"
    source.write_text("".join(json.dumps({"query": f"q{i}"}) + "\n" for i in range(10)))

    _write_training_sample(source, tmp_path / "smoke", rows=4, seed=42)

    rows = (tmp_path / "smoke" / "training.jsonl").read_text().splitlines()
    assert len(rows) == 4
    assert set(rows) <= set(source.read_text().splitlines())
    assert not (tmp_path / "smoke" / "eval_beir").exists()


def _write_beir(root: Path) -> None:
    beir = root / "eval_beir"
    (beir / "qrels").mkdir(parents=True)
    (root / "training.jsonl").write_text("".join(json.dumps({"query": f"q{i}"}) + "\n" for i in range(10)))
    (beir / "corpus.jsonl").write_text("".join(json.dumps({"_id": f"d{i}", "text": "t"}) + "\n" for i in range(4)))
    (beir / "queries.jsonl").write_text("".join(json.dumps({"_id": f"q{i}", "text": "t"}) + "\n" for i in range(5)))
    (beir / "qrels" / "test.tsv").write_text(
        "query-id\tcorpus-id\tscore\n"
        "q0\td0\t1\n"
        "q0\td0\t1\n"  # duplicate judgment the BEIR loader rejects
        "q1\td1\t1\n"
        "q2\td2\t1\n"
        "q3\td3\t1\n"
        "q4\td0\t1\n"
    )


def test_write_subsampled_caps_rows_and_dedupes_qrels(tmp_path: Path) -> None:
    src, dst = tmp_path / "src", tmp_path / "dst"
    _write_beir(src)

    _write_subsampled(src, dst, max_train_rows=3, max_eval_queries=2, seed=42)

    assert len((dst / "training.jsonl").read_text().splitlines()) == 3

    qrels = (dst / "eval_beir" / "qrels" / "test.tsv").read_text().splitlines()
    assert qrels[0] == "query-id\tcorpus-id\tscore"
    judgments = [tuple(line.split("\t")[:2]) for line in qrels[1:]]
    assert len(judgments) == len(set(judgments))
    kept_queries = {query_id for query_id, _ in judgments}
    assert len(kept_queries) == 2

    queries = [json.loads(line)["_id"] for line in (dst / "eval_beir" / "queries.jsonl").read_text().splitlines()]
    assert set(queries) == kept_queries
    assert (dst / "eval_beir" / "corpus.jsonl").read_text() == (src / "eval_beir" / "corpus.jsonl").read_text()


def test_write_subsampled_keeps_everything_under_caps(tmp_path: Path) -> None:
    src, dst = tmp_path / "src", tmp_path / "dst"
    _write_beir(src)

    _write_subsampled(src, dst, max_train_rows=100, max_eval_queries=100, seed=42)

    assert len((dst / "training.jsonl").read_text().splitlines()) == 10
    assert len((dst / "eval_beir" / "qrels" / "test.tsv").read_text().splitlines()) == 1 + 5
    assert len((dst / "eval_beir" / "queries.jsonl").read_text().splitlines()) == 5


def test_write_subsampled_keeps_everything_without_caps(tmp_path: Path) -> None:
    src, dst = tmp_path / "src", tmp_path / "dst"
    _write_beir(src)

    _write_subsampled(src, dst, max_train_rows=None, max_eval_queries=None, seed=42)

    assert len((dst / "training.jsonl").read_text().splitlines()) == 10
    # Still unique-keyed: the duplicate q0/d0 judgment is dropped.
    assert len((dst / "eval_beir" / "qrels" / "test.tsv").read_text().splitlines()) == 1 + 5
    assert len((dst / "eval_beir" / "queries.jsonl").read_text().splitlines()) == 5


@pytest.fixture
def source_pod():
    from kubernetes import client as k8s

    return k8s.V1Pod(
        metadata=k8s.V1ObjectMeta(namespace="nemo-helix", name="dep-ws-x-server-abc", uid="pod-uid"),
        status=k8s.V1PodStatus(message="HF_TOKEN=hunter2"),
        spec=k8s.V1PodSpec(
            node_name="node-a",
            tolerations=[k8s.V1Toleration(key="gpu", operator="Exists")],
            init_containers=[k8s.V1Container(name="puller")],
            containers=[
                k8s.V1Container(
                    name="server", volume_mounts=[k8s.V1VolumeMount(name="weights", mount_path="/model-store")]
                )
            ],
            volumes=[
                k8s.V1Volume(
                    name="weights",
                    persistent_volume_claim=k8s.V1PersistentVolumeClaimVolumeSource(claim_name="dep-vol-weights"),
                )
            ],
        ),
    )


def test_collect_substrate_k8s_logs_writes_describe_current_and_previous_logs(tmp_path: Path, source_pod) -> None:
    api = MagicMock()
    api.list_pod_for_all_namespaces.return_value.items = [source_pod]
    api.read_namespaced_pod_status.return_value.status.phase = "Succeeded"
    api.read_namespaced_pod_log.side_effect = lambda *a, **kw: (
        "total 0" if "container" not in kw else "crashed attempt log" if kw["previous"] else "current log"
    )
    with patch("kubernetes.config.new_client_from_config"), patch("kubernetes.client.CoreV1Api", return_value=api):
        assert customizer_jobs._collect_substrate_k8s_logs("ws", "x-server", tmp_path) is True

    selector = api.list_pod_for_all_namespaces.call_args.kwargs["label_selector"]
    assert "nemo.nvidia.com/deployment-name=x-server" in selector
    assert (tmp_path / "k8s-logs-dep-ws-x-server-abc-server-previous.txt").read_text() == "crashed attempt log"
    assert (tmp_path / "k8s-logs-dep-ws-x-server-abc-server.txt").read_text() == "current log"
    assert (tmp_path / "k8s-logs-dep-ws-x-server-abc-puller.txt").exists()
    describe = (tmp_path / "k8s-describe-dep-ws-x-server-abc.txt").read_text()
    assert "hunter2" not in describe
    assert "HF_TOKEN=<redacted>" in describe

    namespace, manifest = api.create_namespaced_pod.call_args.args
    assert namespace == source_pod.metadata.namespace
    assert manifest["spec"]["nodeName"] == "node-a"
    assert manifest["spec"]["tolerations"] == source_pod.spec.tolerations
    assert api.delete_namespaced_pod.call_args.args == (manifest["metadata"]["name"], namespace)
    assert manifest["spec"]["volumes"][0]["persistentVolumeClaim"] == {
        "claimName": "dep-vol-weights",
        "readOnly": True,
    }
    listing = (tmp_path / "k8s-model-store-dep-ws-x-server-abc.txt").read_text()
    assert listing == "PVC dep-vol-weights mounted at /model-store:\ntotal 0"


def test_model_store_claim_name_is_none_without_a_model_store_mount(source_pod) -> None:
    source_pod.spec.containers[0].volume_mounts = None
    assert customizer_jobs._model_store_claim_name(source_pod) is None


def test_inspection_pod_cleanup_after_timeout(tmp_path: Path, source_pod) -> None:
    api = MagicMock()
    source_pod.spec.node_name = None
    api.create_namespaced_pod.side_effect = TimeoutError("create timed out")
    api.delete_namespaced_pod.side_effect = OSError("delete failed")
    path = tmp_path / "listing.txt"
    customizer_jobs._write_model_store_listing(api, source_pod, path)
    namespace, manifest = api.create_namespaced_pod.call_args.args
    assert "nodeName" not in manifest["spec"]
    assert api.delete_namespaced_pod.call_args.args == (manifest["metadata"]["name"], namespace)
    assert "create timed out" in path.read_text() and "delete failed" in path.read_text()


@pytest.mark.parametrize("auto", [False, True])
def test_log_write_failure_preserves_readiness_error_and_teardown(auto: bool) -> None:
    client = MagicMock()
    error = RuntimeError("not ready")
    with (
        patch.object(customizer_jobs, "_save_substrate_logs", side_effect=OSError("disk full")),
        patch.object(customizer_jobs, "wait_until_routable", side_effect=error),
        patch.object(customizer_jobs, "_find_model_deployment", return_value=("dep", "cfg")),
        patch.object(customizer_jobs, "_wait_for_deployment_ready", side_effect=error),
        patch.object(customizer_jobs.ModelsClient, "from_client"),
        patch.object(customizer_jobs, "delete_deployment") as delete,
        pytest.raises(RuntimeError) as caught,
    ):
        if auto:
            customizer_jobs.wait_for_auto_deployment(client, "ws", "model")
        else:
            customizer_jobs._deploy_and_wait(client, "ws", "dep", "cfg", ready_timeout=1, gateway_timeout=1)
    assert caught.value is error
    delete.assert_called_once_with(client, "ws", "dep", "cfg")


@pytest.mark.parametrize("gone", ["DELETED", "not_found"])
def test_delete_deployment_deletes_config_only_after_deployment_is_gone(gone: str) -> None:
    models = MagicMock()
    calls: list[str] = []
    models.delete_deployment.side_effect = lambda **_: calls.append("delete_deployment")
    final = (
        NotFoundError(httpx.Response(404, request=httpx.Request("GET", "http://x")))
        if gone == "not_found"
        else MagicMock(**{"data.return_value.status": "DELETED"})
    )
    models.get_deployment.side_effect = [MagicMock(**{"data.return_value.status": "DELETING"}), final]
    models.delete_deployment_config.side_effect = lambda **_: calls.append(
        f"delete_config after {models.get_deployment.call_count} polls"
    )
    with patch.object(customizer_jobs.ModelsClient, "from_client", return_value=models):
        customizer_jobs.delete_deployment(MagicMock(), "ws", "dep", "cfg", poll_interval=0)
    assert calls == ["delete_deployment", "delete_config after 2 polls"]


def test_collect_substrate_k8s_logs_reports_no_pods_without_kubeconfig(tmp_path: Path) -> None:
    with patch("kubernetes.config.new_client_from_config", side_effect=OSError("no config")):
        assert customizer_jobs._collect_substrate_k8s_logs("ws", "x-server", tmp_path) is False
    assert list(tmp_path.iterdir()) == []


def test_collect_substrate_logs_falls_back_to_kubernetes_when_docker_is_unavailable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("JOB_LOGS_DIR", str(tmp_path))
    seen: list[str] = []

    def fake_k8s(workspace: str, substrate_name: str, log_dir: Path) -> bool:
        seen.append(substrate_name)
        return substrate_name.endswith("-server")

    with (
        patch.dict("sys.modules", {"docker": None}),
        patch.object(customizer_jobs, "_collect_substrate_k8s_logs", side_effect=fake_k8s),
    ):
        customizer_jobs._collect_substrate_logs("ws", "dep")

    assert sorted(seen) == ["dep-puller", "dep-server"]
    assert not (tmp_path / "containers-dep-server.txt").exists()
    assert "No Docker containers or Kubernetes pods" in (tmp_path / "containers-dep-puller.txt").read_text()
