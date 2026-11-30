# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import json
import sys
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import MagicMock

import pytest
from nemo_safe_synthesizer.config.inference_environment import InferenceEnvironment
from nemo_safe_synthesizer_plugin.tasks.safe_synthesizer.adapter_resolution import (
    EMBEDDED_RUN_CONFIG_NAME,
    embed_run_config_in_adapter,
    is_adapter_reuse_requested,
    is_peft_adapter_directory,
    resolve_prior_training_workdir,
)


def _write_adapter_dir(tmp_path: Path, *, include_metadata: bool = True) -> Path:
    adapter_dir = tmp_path / "adapter"
    adapter_dir.mkdir(parents=True)
    (adapter_dir / "adapter_config.json").write_text("{}", encoding="utf-8")
    (adapter_dir / "adapter_model.safetensors").write_bytes(b"stub")
    if include_metadata:
        (adapter_dir / "metadata_v2.json").write_text(
            json.dumps(
                {
                    "workdir": {
                        "config_name": "default",
                        "dataset_name": "data",
                        "run_name": "2026-01-01T00:00:00",
                    }
                }
            ),
            encoding="utf-8",
        )
    return adapter_dir


def test_is_peft_adapter_directory(tmp_path):
    adapter_dir = _write_adapter_dir(tmp_path)
    assert is_peft_adapter_directory(adapter_dir)
    assert not is_peft_adapter_directory(tmp_path / "missing")


def test_embed_run_config_in_adapter(tmp_path):
    run_root = tmp_path / "run"
    train_dir = run_root / "train"
    adapter_dir = train_dir / "adapter"
    adapter_dir.mkdir(parents=True)
    (adapter_dir / "adapter_config.json").write_text("{}", encoding="utf-8")
    (train_dir / EMBEDDED_RUN_CONFIG_NAME).write_text('{"generation": {"num_records": 1}}', encoding="utf-8")

    embed_run_config_in_adapter(adapter_dir)

    assert (adapter_dir / EMBEDDED_RUN_CONFIG_NAME).is_file()


def test_resolve_prior_training_workdir_from_output_adapter_copy(tmp_path, monkeypatch):
    output_dir = tmp_path / "nss-output"
    work_dir = output_dir / "work" / "default---data" / "2026-01-01T00:00:00"
    adapter_dir = work_dir / "train" / "adapter"
    adapter_dir.mkdir(parents=True)
    (adapter_dir / "adapter_config.json").write_text("{}", encoding="utf-8")
    (adapter_dir / "adapter_model.safetensors").write_bytes(b"stub")
    (work_dir / "dataset").mkdir()
    (work_dir / "dataset" / "training.csv").write_text("value\n1\n", encoding="utf-8")
    (work_dir / "train" / EMBEDDED_RUN_CONFIG_NAME).write_text("{}", encoding="utf-8")
    (adapter_dir / "metadata_v2.json").write_text("{}", encoding="utf-8")

    copied_adapter = _write_adapter_dir(output_dir, include_metadata=True)

    monkeypatch.chdir(tmp_path)
    workdir = resolve_prior_training_workdir("./nss-output/adapter")
    assert workdir.adapter_path == adapter_dir
    assert copied_adapter.is_dir()


def test_materialize_workdir_from_downloaded_adapter(tmp_path):
    adapter_dir = _write_adapter_dir(tmp_path)
    (adapter_dir / EMBEDDED_RUN_CONFIG_NAME).write_text("{}", encoding="utf-8")

    workdir = resolve_prior_training_workdir(adapter_dir)
    assert workdir.adapter_path.is_dir()
    assert (workdir.train.config).is_file()


def test_is_adapter_reuse_requested_for_local_adapter(tmp_path, monkeypatch):
    pytest.importorskip("nemo_safe_synthesizer.config.job")
    from nemo_safe_synthesizer_plugin.job_config import SafeSynthesizerJobConfig

    output_dir = tmp_path / "nss-output"
    _write_adapter_dir(output_dir)
    work_dir = output_dir / "work" / "default---data" / "2026-01-01T00:00:00" / "train" / "adapter"
    work_dir.mkdir(parents=True)
    (work_dir / "adapter_model.safetensors").write_bytes(b"stub")

    monkeypatch.chdir(tmp_path)
    job_config = SafeSynthesizerJobConfig.model_validate(
        {
            "data_source": "default/data#input.csv",
            "config": {"training": {"pretrained_model": "./nss-output/adapter"}},
        }
    )
    assert is_adapter_reuse_requested(job_config) is True


def test_is_adapter_reuse_requested_for_pretrained_model_job(tmp_path):
    pytest.importorskip("nemo_safe_synthesizer.config.job")
    from nemo_safe_synthesizer_plugin.job_config import SafeSynthesizerJobConfig

    job_config = SafeSynthesizerJobConfig.model_validate(
        {
            "data_source": "default/data#input.csv",
            "pretrained_model_job": "prior-safe-synth-job",
            "config": {},
        }
    )
    assert is_adapter_reuse_requested(job_config) is True


@pytest.mark.parametrize("with_provider", [True, False])
def test_generation_from_prior_adapter_routes_pii_inference_to_the_provider(tmp_path, monkeypatch, with_provider):
    pytest.importorskip("nemo_safe_synthesizer.config.job")
    from nemo_safe_synthesizer_plugin.job_config import SafeSynthesizerJobConfig
    from nemo_safe_synthesizer_plugin.tasks.safe_synthesizer import adapter_resolution

    calls = []

    class FakeSafeSynthesizer:
        def __init__(self, config, workdir, inference=None):
            self.results = SimpleNamespace()
            if inference is not None:
                calls.append(("inference", inference))

        def load_from_save_path(self):
            calls.append(("load_from_save_path",))
            return self

        def generate(self):
            calls.append(("generate",))
            return self

        def evaluate(self):
            calls.append(("evaluate",))
            return self

        def save_results(self):
            return None

    library_builder = ModuleType("nemo_safe_synthesizer.sdk.library_builder")
    setattr(library_builder, "SafeSynthesizer", FakeSafeSynthesizer)
    monkeypatch.setitem(sys.modules, "nemo_safe_synthesizer.sdk.library_builder", library_builder)
    from nemo_safe_synthesizer_plugin.tasks.safe_synthesizer.pii_inference import (
        PII_INFERENCE_TIMEOUT_SECONDS,
        PiiInference,
    )

    parent_workdir = SimpleNamespace(adapter_path=tmp_path / "adapter")
    monkeypatch.setattr(adapter_resolution, "resolve_prior_training_workdir", lambda location: parent_workdir)
    saved_config = tmp_path / EMBEDDED_RUN_CONFIG_NAME
    saved_config.write_text(json.dumps({"replace_pii": {"globals": {}, "steps": []}}), encoding="utf-8")
    monkeypatch.setattr(
        adapter_resolution,
        "create_generation_workdir",
        lambda parent, save_path: MagicMock(source_config=saved_config),
    )
    monkeypatch.setattr(adapter_resolution, "_apply_generation_overrides", lambda ss, job_config, pii_inference: None)
    job_config = SafeSynthesizerJobConfig.model_validate({"data_source": "default/data#input.csv", "config": {}})
    pii_inference = PiiInference(endpoint_url="http://127.0.0.1:4321/v1", model_id="nvidia/pii-model")

    adapter_resolution.run_generation_from_prior_adapter(
        job_config,
        None,
        tmp_path,
        adapter_location=str(tmp_path / "adapter"),
        pii_inference=pii_inference if with_provider else None,
    )

    expected_inference = [
        (
            "inference",
            InferenceEnvironment(
                endpoint="http://127.0.0.1:4321/v1",
                model_id="nvidia/pii-model",
                timeout_seconds=PII_INFERENCE_TIMEOUT_SECONDS,
            ),
        )
    ]
    assert [call for call in calls if call[0] == "inference"] == (expected_inference if with_provider else [])
    assert calls[-2:] == [("generate",), ("evaluate",)]
    assert json.loads(saved_config.read_text(encoding="utf-8")) == {"replace_pii": {}}


@pytest.mark.parametrize(
    ("saved_replace_pii", "with_provider", "expected_replay"),
    [(None, False, False), (None, True, True), ({}, False, True)],
)
def test_generation_overrides_skip_pii_replay_that_would_start_a_local_llm(
    saved_replace_pii, with_provider, expected_replay
):
    pytest.importorskip("nemo_safe_synthesizer.config.job")
    from nemo_safe_synthesizer_plugin.job_config import SafeSynthesizerJobConfig, SafeSynthesizerParameters
    from nemo_safe_synthesizer_plugin.tasks.safe_synthesizer import adapter_resolution
    from nemo_safe_synthesizer_plugin.tasks.safe_synthesizer.pii_inference import PiiInference

    job_config = SafeSynthesizerJobConfig.model_validate({"data_source": "default/data#input.csv", "config": {}})
    ss = MagicMock(_nss_config=SafeSynthesizerParameters.model_validate({"replace_pii": saved_replace_pii}))
    pii_inference = PiiInference(endpoint_url="http://127.0.0.1:4321/v1", model_id="nvidia/pii-model")

    adapter_resolution._apply_generation_overrides(ss, job_config, pii_inference if with_provider else None)

    assert ss._nss_config.evaluation.pii_replay_enabled is expected_replay
    assert job_config.config.evaluation.pii_replay_enabled is True
