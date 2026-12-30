# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Unit tests for automodel config compilation functions."""

import json
import sys
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import Any
from unittest.mock import MagicMock, patch

import pytest
from nhx.automodel.entities.values import FusedAdamOptions
from nhx.automodel.tasks.training.backends.config import (
    _build_base_model,
    _build_integrations,
    _build_peft,
    _configure_chat_dataset,
    _configure_moe_backend,
    _configure_retrieval_dataset,
    _configure_sft_dataset,
    _resolve_optimizer_target,
    compile_automodel_config,
    estimate_steps_per_epoch,
    resolve_compiled_recipe,
    resolve_warmup_steps,
)
from nhx.automodel.tasks.training.datasets.preparation import PreparedDataset
from nhx.automodel.tasks.training.schemas import (
    FinetuningType,
    ModuleSelectorConfig,
    Precision,
    RetrievalConfig,
    TrainingRecipe,
    TrainingStepConfig,
    TrainingType,
)


def _hf_config(**overrides: object) -> SimpleNamespace:
    """A checkpoint config whose nested language configs are None.

    The expert walk reads these names. A MagicMock invents a new child for each
    one and never repeats an id, so the walk allocates until the worker is killed.
    """
    config = SimpleNamespace(
        architectures=None,
        num_local_experts=None,
        num_experts=None,
        n_routed_experts=None,
        text_config=None,
        thinker_config=None,
        language_config=None,
        llm_config=None,
    )
    for name, value in overrides.items():
        setattr(config, name, value)
    return config


class _AutoConfig:
    @staticmethod
    def from_pretrained(path: str, trust_remote_code: bool = False) -> SimpleNamespace:
        return _hf_config()


class _AutoTokenizer:
    @staticmethod
    def from_pretrained(path: str, trust_remote_code: bool = False) -> SimpleNamespace:
        return SimpleNamespace(vocab_size=None)


class _TransformersStandIn(ModuleType):
    AutoConfig = _AutoConfig
    AutoTokenizer = _AutoTokenizer


@pytest.fixture(autouse=True)
def _transformers_module(monkeypatch: pytest.MonkeyPatch) -> None:
    """Supply `transformers` for the AutoConfig patches without leaking one.

    config.py imports transformers inside the functions that need it, so it is
    only wanted while a test runs -- and only when the real package is absent,
    which is the training image's arrangement, not necessarily the test env's.

    Installed at module scope with setdefault it won permanently whenever this
    file happened to import before anything had loaded the real package, and the
    MagicMock then leaked across the whole xdist worker. services/unsloth does
    `from transformers import TrainerCallback` at call time, so its
    HfTrainerProgressCallback became a mock subclass whose hooks did nothing --
    two of its tests passed vacuously or failed depending on collection order.
    """
    try:
        import transformers  # noqa: F401
    except ImportError:
        monkeypatch.setitem(sys.modules, "transformers", _TransformersStandIn("transformers"))


CONFIG_MODULE = "nhx.automodel.tasks.training.backends.config"
MODEL_REGISTRY_PATCH = f"{CONFIG_MODULE}.ModelRegistry"


@pytest.fixture
def mock_customizer_config() -> MagicMock:
    """Create a mock TrainingStepConfig for testing."""
    config = MagicMock()
    config.model.path = "/models/test-model"
    config.model.name = "test/model"
    config.model.tokenizer_backend = None
    config.dataset.mask_generation_prompt = False
    config.training.freeze_modules = None
    config.training.unfreeze_modules = None
    return config


@pytest.fixture
def temp_dataset_files(tmp_path: Path) -> tuple[Path, Path]:
    """Create temporary dataset files for testing."""
    train_file = tmp_path / "train.jsonl"
    val_file = tmp_path / "validation.jsonl"
    train_file.write_text('{"messages": [{"role": "user", "content": "test"}]}\n')
    val_file.write_text('{"messages": [{"role": "user", "content": "test"}]}\n')
    return train_file, val_file


class TestConfigureChatDataset:
    """Tests for _configure_chat_dataset function."""

    def test_chat_dataset_includes_split_attribute(
        self,
        mock_customizer_config: MagicMock,
        temp_dataset_files: tuple[Path, Path],
        mocker,
    ) -> None:
        train_file, val_file = temp_dataset_files
        cfg: dict[str, Any] = {}

        mocker.patch(f"{CONFIG_MODULE}.resolve_chat_template", return_value="mock_template")
        mock_customizer_config.parallelism.pipeline_parallel_size = 1
        _configure_chat_dataset(cfg, mock_customizer_config, train_file, val_file, seq_length=2048)

        assert "dataset" in cfg
        assert "validation_dataset" in cfg
        assert cfg["dataset"]["split"] == "train"
        assert cfg["validation_dataset"]["split"] == "validation"

    @pytest.mark.parametrize("mask_generation_prompt", [False, True], ids=["default", "masked"])
    def test_chat_dataset_includes_required_fields(
        self,
        mock_customizer_config: MagicMock,
        temp_dataset_files: tuple[Path, Path],
        mocker,
        mask_generation_prompt: bool,
    ) -> None:
        """mask_generation_prompt reaches both splits only when asked; unset keeps ChatDataset's default."""
        train_file, val_file = temp_dataset_files
        cfg: dict[str, Any] = {}

        mocker.patch(f"{CONFIG_MODULE}.resolve_chat_template", return_value="mock_template")
        mock_customizer_config.parallelism.pipeline_parallel_size = 1
        mock_customizer_config.dataset.mask_generation_prompt = mask_generation_prompt
        _configure_chat_dataset(cfg, mock_customizer_config, train_file, val_file, seq_length=2048)

        assert cfg["dataset"]["_target_"] == "nemo_automodel.components.datasets.llm.chat_dataset.ChatDataset"
        assert cfg["dataset"]["path_or_dataset_id"] == str(train_file)
        assert cfg["dataset"]["seq_length"] == 2048
        assert cfg["dataset"]["chat_template"] == "mock_template"
        for split in ("dataset", "validation_dataset"):
            assert cfg[split].get("mask_generation_prompt") is (True if mask_generation_prompt else None)


class TestConfigureSftDataset:
    """Tests for _configure_sft_dataset function."""

    def test_sft_dataset_includes_split_attribute(
        self,
        temp_dataset_files: tuple[Path, Path],
        mock_customizer_config: MagicMock,
    ) -> None:
        train_file, val_file = temp_dataset_files
        cfg: dict[str, Any] = {}

        mock_customizer_config.parallelism.pipeline_parallel_size = 1
        _configure_sft_dataset(
            cfg,
            mock_customizer_config,
            train_file,
            val_file,
            question_col="prompt",
            answer_col="completion",
            seq_length=2048,
        )

        assert "dataset" in cfg
        assert "validation_dataset" in cfg
        assert cfg["dataset"]["split"] == "train"
        assert cfg["validation_dataset"]["split"] == "validation"

    def test_sft_dataset_includes_required_fields(
        self,
        temp_dataset_files: tuple[Path, Path],
        mock_customizer_config: MagicMock,
    ) -> None:
        train_file, val_file = temp_dataset_files
        cfg: dict[str, Any] = {}

        mock_customizer_config.parallelism.pipeline_parallel_size = 1
        _configure_sft_dataset(
            cfg,
            mock_customizer_config,
            train_file,
            val_file,
            question_col="prompt",
            answer_col="completion",
            seq_length=2048,
        )

        assert (
            cfg["dataset"]["_target_"]
            == "nemo_automodel.components.datasets.llm.column_mapped_text_instruction_dataset.ColumnMappedTextInstructionDataset"
        )
        assert cfg["dataset"]["path_or_dataset_id"] == str(train_file)
        assert cfg["dataset"]["seq_length"] == 2048
        assert cfg["dataset"]["column_mapping"]["question"] == "prompt"
        assert cfg["dataset"]["column_mapping"]["answer"] == "completion"
        assert cfg["dataset"]["answer_only_loss_mask"] is True
        assert cfg["dataset"]["padding"] == "do_not_pad"
        assert cfg["dataset"]["truncation"] == "longest_first"

    def test_sft_dataset_rejects_mask_generation_prompt(
        self,
        temp_dataset_files: tuple[Path, Path],
        mock_customizer_config: MagicMock,
    ) -> None:
        """Prompt/completion rows have no chat-template generation prompt to leave out of the loss."""
        train_file, val_file = temp_dataset_files
        mock_customizer_config.dataset.mask_generation_prompt = True

        with pytest.raises(ValueError, match="chat-format"):
            _configure_sft_dataset(
                {},
                mock_customizer_config,
                train_file,
                val_file,
                question_col="prompt",
                answer_col="completion",
                seq_length=2048,
            )


class TestConfigureRetrievalDataset:
    def test_bi_encoder_uses_bi_encoder_collator(
        self,
        tmp_path: Path,
        mock_customizer_config: MagicMock,
    ) -> None:
        train_file = tmp_path / "train.jsonl"
        val_file = tmp_path / "validation.jsonl"
        train_file.write_text('{"query":"q","pos_doc":"p","neg_doc":["n"]}\n')
        val_file.write_text('{"query":"q","pos_doc":"p","neg_doc":["n"]}\n')
        cfg: dict[str, Any] = {}

        _configure_retrieval_dataset(
            cfg,
            mock_customizer_config,
            train_file,
            val_file,
            seed=42,
            retrieval_config=RetrievalConfig(),
            recipe=TrainingRecipe.BI_ENCODER,
        )

        assert cfg["dataloader"]["dataset"]["model_type"] == "bi_encoder"
        assert cfg["dataloader"]["collate_fn"]["_target_"].endswith("BiEncoderCollator")

    @pytest.mark.parametrize(
        ("base_config", "collator", "prompt_template"),
        [
            (
                {"model_type": "llama_bidirec", "architectures": ["LlamaBidirectionalModel"]},
                "nemo_automodel.components.datasets.llm.CrossEncoderCollator",
                "question:{query} \n \n passage:{passage}",
            ),
            (
                {"model_type": "qwen3", "architectures": ["Qwen3ForCausalLM"]},
                "nemo_automodel.components.models.qwen3_reranker.collator.Qwen3ContextAwareRerankerCollator",
                None,
            ),
        ],
        ids=["classifier-head", "qwen3-causal-reranker"],
    )
    def test_cross_encoder_collator_matches_the_scoring_head(
        self,
        tmp_path: Path,
        mock_customizer_config: MagicMock,
        base_config: dict[str, Any],
        collator: str,
        prompt_template: str | None,
    ) -> None:
        """A Qwen3 causal reranker trains on its own prompt, the one Automodel and vLLM score it with."""
        base = tmp_path / "base"
        base.mkdir()
        (base / "config.json").write_text(json.dumps(base_config))
        mock_customizer_config.model.path = str(base)
        train_file = tmp_path / "train.jsonl"
        val_file = tmp_path / "validation.jsonl"
        train_file.write_text('{"query":"q","pos_doc":"p","neg_doc":["n"]}\n')
        val_file.write_text('{"query":"q","pos_doc":"p","neg_doc":["n"]}\n')
        cfg: dict[str, Any] = {}

        _configure_retrieval_dataset(
            cfg,
            mock_customizer_config,
            train_file,
            val_file,
            seed=42,
            retrieval_config=RetrievalConfig(),
            recipe=TrainingRecipe.CROSS_ENCODER,
        )

        assert cfg["dataloader"]["dataset"]["model_type"] == "cross_encoder"
        for loader in ("dataloader", "validation_dataloader"):
            assert cfg[loader]["collate_fn"]["_target_"] == collator
            assert cfg[loader]["collate_fn"]["rerank_max_length"] == 512
            assert cfg[loader]["collate_fn"].get("prompt_template") == prompt_template

    def test_cross_encoder_stops_for_a_causal_reranker_without_a_known_prompt(
        self, tmp_path: Path, mock_customizer_config: MagicMock, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A causal reranker Automodel adds later fails at setup until Helix knows its prompt."""

        class NewCausalReranker:
            @classmethod
            def can_generate(cls) -> bool:
                return True

        loaded: list[tuple[Path, bool]] = []
        new_model_config = SimpleNamespace(model_type="new_model", architectures=["NewModelForCausalLM"])

        def load(model_path: Path, *, trust_remote_code: bool) -> SimpleNamespace:
            loaded.append((model_path, trust_remote_code))
            return new_model_config

        registry = "nhx.automodel.tasks.training.backends.registry"
        monkeypatch.setattr(f"{registry}._load_checkpoint_config", load)
        monkeypatch.setattr(
            f"{registry}._automodel_cross_encoder_class",
            lambda config: NewCausalReranker if config is new_model_config else None,
        )
        base = tmp_path / "base"
        mock_customizer_config.model.path = str(base)
        mock_customizer_config.model.trust_remote_code = True
        train_file = tmp_path / "train.jsonl"
        train_file.write_text('{"query":"q","pos_doc":"p","neg_doc":["n"]}\n')

        with pytest.raises(ValueError, match="NewCausalReranker yes/no reranker"):
            _configure_retrieval_dataset(
                {},
                mock_customizer_config,
                train_file,
                train_file,
                seed=42,
                retrieval_config=RetrievalConfig(),
                recipe=TrainingRecipe.CROSS_ENCODER,
            )
        # The checkpoint loads with the job's flag, as Automodel's loader does.
        assert loaded == [(base, True)]

    def test_bi_encoder_strips_trailing_space_from_nemotron_prefixes(
        self,
        tmp_path: Path,
        mock_customizer_config: MagicMock,
    ) -> None:
        train_file = tmp_path / "train.jsonl"
        val_file = tmp_path / "validation.jsonl"
        train_file.write_text('{"query":"q","pos_doc":"p","neg_doc":["n"]}\n')
        val_file.write_text('{"query":"q","pos_doc":"p","neg_doc":["n"]}\n')
        cfg: dict[str, Any] = {}

        _configure_retrieval_dataset(
            cfg,
            mock_customizer_config,
            train_file,
            val_file,
            seed=42,
            retrieval_config=RetrievalConfig(
                train_n_passages=7,
                query_max_length=256,
                passage_max_length=384,
                query_prefix="query: ",
                passage_prefix="passage: ",
            ),
            recipe=TrainingRecipe.BI_ENCODER,
        )

        collator = cfg["dataloader"]["collate_fn"]
        assert collator["query_prefix"] == "query:"
        assert collator["passage_prefix"] == "passage:"
        assert collator["q_max_len"] == 256
        assert collator["p_max_len"] == 384
        assert cfg["dataloader"]["dataset"]["n_passages"] == 7


class TestConfigureMoeBackend:
    """Tests for _configure_moe_backend function."""

    def _make_config(
        self,
        model_path: str = "/models/test-model",
        num_nodes: int = 1,
        num_gpus_per_node: int = 1,
        tensor_parallel_size: int = 1,
        expert_parallel_size: int | None = None,
        architecture: str | None = "NemotronHForCausalLM",
        num_experts: int | None = 8,
    ) -> MagicMock:
        config = MagicMock()
        config.model.path = model_path
        config.model.checkpoint_model_name = architecture
        config.model.num_experts = num_experts
        config.parallelism.num_nodes = num_nodes
        config.parallelism.num_gpus_per_node = num_gpus_per_node
        config.parallelism.tensor_parallel_size = tensor_parallel_size
        config.parallelism.expert_parallel_size = expert_parallel_size
        return config

    @patch(MODEL_REGISTRY_PATCH)
    def test_moe_model_gets_backend_and_parallelizer(self, mock_registry) -> None:
        mock_registry.model_arch_name_to_cls = {"NemotronHForCausalLM": MagicMock()}

        cfg: dict[str, Any] = {"model": {}}
        with patch(f"{CONFIG_MODULE}._read_config_dict", side_effect=AssertionError("traits already recorded")) as load:
            _configure_moe_backend(cfg, self._make_config(num_gpus_per_node=8, expert_parallel_size=8))
        load.assert_not_called()

        assert cfg["model"]["backend"] == {
            "_target_": "nemo_automodel.components.models.common.utils.BackendConfig",
            "dispatcher": "torch",
        }

    @patch(MODEL_REGISTRY_PATCH)
    def test_requested_backend_settings_survive_the_moe_default(self, mock_registry) -> None:
        """The torch-dispatcher default sits under whatever the job spec asked for."""
        mock_registry.model_arch_name_to_cls = {"NemotronHForCausalLM": MagicMock()}
        cfg: dict[str, Any] = {
            "model": {
                "backend": {
                    "_target_": "nemo_automodel.components.models.common.utils.BackendConfig",
                    "dispatcher": "deepep",
                    "experts": "gmm",
                }
            }
        }

        _configure_moe_backend(cfg, self._make_config(num_gpus_per_node=8, expert_parallel_size=8))

        assert cfg["model"]["backend"] == {
            "_target_": "nemo_automodel.components.models.common.utils.BackendConfig",
            "dispatcher": "deepep",
            "experts": "gmm",
        }

    @patch(MODEL_REGISTRY_PATCH)
    def test_moe_multi_gpu_tp_gt1_raises(self, mock_registry) -> None:
        mock_registry.model_arch_name_to_cls = {"NemotronHForCausalLM": MagicMock()}

        cfg: dict[str, Any] = {"model": {}}
        with pytest.raises(ValueError, match=r"Tensor parallelism.*not supported.*MoE"):
            _configure_moe_backend(
                cfg,
                self._make_config(num_gpus_per_node=8, tensor_parallel_size=2, expert_parallel_size=4),
            )

    @patch(MODEL_REGISTRY_PATCH)
    def test_moe_multi_gpu_ep_not_set_raises(self, mock_registry) -> None:
        mock_registry.model_arch_name_to_cls = {"NemotronHForCausalLM": MagicMock()}

        cfg: dict[str, Any] = {"model": {}}
        with pytest.raises(ValueError, match=r"expert_parallel_size.*not set.*requires expert_parallel_size > 1"):
            _configure_moe_backend(
                cfg,
                self._make_config(num_gpus_per_node=8, expert_parallel_size=None),
            )

    @patch(MODEL_REGISTRY_PATCH)
    def test_moe_multi_gpu_ep_eq1_raises(self, mock_registry) -> None:
        mock_registry.model_arch_name_to_cls = {"NemotronHForCausalLM": MagicMock()}

        cfg: dict[str, Any] = {"model": {}}
        with pytest.raises(ValueError, match=r"expert_parallel_size is 1.*requires expert_parallel_size > 1"):
            _configure_moe_backend(
                cfg,
                self._make_config(num_gpus_per_node=8, expert_parallel_size=1),
            )

    @patch(MODEL_REGISTRY_PATCH)
    def test_moe_single_gpu_skips_multi_gpu_validation(self, mock_registry) -> None:
        mock_registry.model_arch_name_to_cls = {"NemotronHForCausalLM": MagicMock()}

        cfg: dict[str, Any] = {"model": {}}
        _configure_moe_backend(cfg, self._make_config(num_gpus_per_node=1, expert_parallel_size=None))

        assert cfg["model"]["backend"]["_target_"] == "nemo_automodel.components.models.common.utils.BackendConfig"

    @patch(MODEL_REGISTRY_PATCH)
    def test_dense_custom_model_no_moe_config(self, mock_registry, monkeypatch: pytest.MonkeyPatch) -> None:
        mock_registry.model_arch_name_to_cls = {"LlamaForCausalLM": MagicMock()}
        monkeypatch.setattr(
            f"{CONFIG_MODULE}._read_config_dict",
            lambda path: {"architectures": ["LlamaForCausalLM"]},
        )

        cfg: dict[str, Any] = {"model": {}}
        _configure_moe_backend(cfg, self._make_config(architecture="LlamaForCausalLM", num_experts=None))

        assert "backend" not in cfg["model"]
        assert "parallelizer" not in cfg

    @patch(MODEL_REGISTRY_PATCH)
    def test_standard_hf_model_no_custom_config(self, mock_registry, monkeypatch: pytest.MonkeyPatch) -> None:
        mock_registry.model_arch_name_to_cls = {}
        monkeypatch.setattr(
            f"{CONFIG_MODULE}._read_config_dict",
            lambda path: {"architectures": ["LlamaForCausalLM"]},
        )

        cfg: dict[str, Any] = {"model": {}}
        _configure_moe_backend(cfg, self._make_config(architecture="LlamaForCausalLM", num_experts=None))

        assert "backend" not in cfg["model"]
        assert "parallelizer" not in cfg

    @patch(MODEL_REGISTRY_PATCH)
    def test_a_checkpoint_id_uses_the_loaded_architecture(self, mock_registry, monkeypatch: pytest.MonkeyPatch) -> None:
        mock_registry.model_arch_name_to_cls = {"MixtralForCausalLM": MagicMock()}
        monkeypatch.setattr(
            f"{CONFIG_MODULE}._read_config_dict",
            lambda path: {
                "architectures": ["MixtralForCausalLM"],
                "num_local_experts": 8,
            },
        )

        cfg: dict[str, Any] = {"model": {}}
        with pytest.raises(ValueError, match=r"expert_parallel_size.*not set.*requires expert_parallel_size > 1"):
            _configure_moe_backend(
                cfg,
                self._make_config(
                    architecture="mistralai/Mixtral-8x7B-v0.1",
                    num_experts=8,
                    num_gpus_per_node=8,
                    expert_parallel_size=None,
                ),
            )

    @patch(MODEL_REGISTRY_PATCH)
    def test_a_nested_language_config_supplies_the_expert_count(
        self, mock_registry, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        mock_registry.model_arch_name_to_cls = {"NemotronH_Omni": MagicMock()}
        monkeypatch.setattr(
            f"{CONFIG_MODULE}._read_config_dict",
            lambda path: {
                "architectures": ["NemotronH_Omni"],
                "text_config": {"n_routed_experts": 128},
            },
        )

        cfg: dict[str, Any] = {"model": {}}
        with pytest.raises(ValueError, match=r"num_experts=128"):
            _configure_moe_backend(
                cfg,
                self._make_config(architecture=None, num_experts=None, num_gpus_per_node=8, expert_parallel_size=None),
            )

    @patch(MODEL_REGISTRY_PATCH)
    def test_missing_architecture_loads_a_moe_config(self, mock_registry, monkeypatch: pytest.MonkeyPatch) -> None:
        mock_registry.model_arch_name_to_cls = {"NemotronHForCausalLM": MagicMock()}
        monkeypatch.setattr(
            f"{CONFIG_MODULE}._read_config_dict",
            lambda path: {
                "architectures": ["NemotronHForCausalLM"],
                "num_local_experts": 8,
            },
        )

        cfg: dict[str, Any] = {"model": {}}
        with pytest.raises(ValueError, match=r"expert_parallel_size.*not set.*requires expert_parallel_size > 1"):
            _configure_moe_backend(
                cfg,
                self._make_config(architecture=None, num_experts=None, num_gpus_per_node=8, expert_parallel_size=None),
            )

    # NemotronHForCausalLM: dense Nano 4B sets no experts; NemotronHConfig's class default is 8.
    @pytest.mark.parametrize(
        ("architecture", "recorded"),
        [("LlamaForCausalLM", None), ("NemotronHForCausalLM", "NemotronHForCausalLM")],
    )
    @patch(MODEL_REGISTRY_PATCH)
    def test_missing_architecture_with_a_dense_config_skips_moe(
        self, mock_registry, architecture: str, recorded: str | None, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        mock_registry.model_arch_name_to_cls = {architecture: MagicMock()}
        monkeypatch.setattr(
            f"{CONFIG_MODULE}._read_config_dict",
            lambda path: {"architectures": [architecture]},
        )

        cfg: dict[str, Any] = {"model": {}}
        _configure_moe_backend(cfg, self._make_config(architecture=recorded, num_experts=None, num_gpus_per_node=8))

        assert "backend" not in cfg["model"]
        assert "parallelizer" not in cfg

    def test_missing_architecture_skips_moe_config(self, monkeypatch: pytest.MonkeyPatch) -> None:
        def _unloadable(path: str) -> None:
            raise OSError(f"cannot load {path}")

        monkeypatch.setattr(f"{CONFIG_MODULE}._read_config_dict", _unloadable)
        cfg: dict[str, Any] = {"model": {}}
        _configure_moe_backend(cfg, self._make_config(architecture=None, num_experts=None))

        assert "backend" not in cfg["model"]
        assert "parallelizer" not in cfg

    @patch(MODEL_REGISTRY_PATCH)
    def test_moe_validation_error_propagates(self, mock_registry) -> None:
        mock_registry.model_arch_name_to_cls = {"NemotronHForCausalLM": MagicMock()}

        cfg: dict[str, Any] = {}
        with pytest.raises(ValueError, match="Tensor parallelism"):
            _configure_moe_backend(
                cfg,
                self._make_config(num_gpus_per_node=8, tensor_parallel_size=4, expert_parallel_size=2),
            )


class TestResolveWarmupSteps:
    """Tests for resolve_warmup_steps function."""

    @staticmethod
    def _resolve(**overrides: int) -> int:
        kwargs: dict[str, int] = {
            "warmup_steps": 50,
            "max_steps": 10,
        }
        kwargs.update(overrides)
        return resolve_warmup_steps(**kwargs)

    def test_warmup_below_decay_steps_is_unchanged(self) -> None:
        assert self._resolve(warmup_steps=5, max_steps=39) == 5

    def test_warmup_clamped_to_one_below_decay_steps(self) -> None:
        # max_steps=10 is the shorter schedule, so warmup must land at 9.
        assert self._resolve(warmup_steps=50) == 9

    def test_warmup_equal_to_decay_steps_is_clamped(self) -> None:
        assert self._resolve(warmup_steps=10) == 9

    def test_single_step_schedule_disables_warmup(self) -> None:
        assert self._resolve(warmup_steps=50, max_steps=1) == 0

    def test_zero_warmup_is_left_alone(self) -> None:
        assert self._resolve(warmup_steps=0) == 0

    def test_clamping_logs_a_warning(self, caplog: pytest.LogCaptureFixture) -> None:
        with caplog.at_level("WARNING"):
            self._resolve(warmup_steps=50)
        assert "clamping warmup_steps to 9" in caplog.text


class TestEstimateStepsPerEpoch:
    """Tests for sequence-packing-aware step estimation."""

    def test_without_packing_uses_raw_sample_count(self) -> None:
        assert estimate_steps_per_epoch(train_samples=9741, batch_size=1024) == 10

    def test_packing_factor_reduces_steps(self) -> None:
        assert estimate_steps_per_epoch(train_samples=9741, batch_size=1024, packing_factor=1.6) == 6

    @pytest.mark.parametrize("packing_factor", [None, 0.0, 1.0])
    def test_non_effective_packing_factor_is_ignored(self, packing_factor: float | None) -> None:
        assert (
            estimate_steps_per_epoch(
                train_samples=9741,
                batch_size=1024,
                packing_factor=packing_factor,
            )
            == 10
        )


def _lora_step_config(**training: Any) -> TrainingStepConfig:
    fixture = (
        Path(__file__).parents[3] / "contract" / "input_configs" / "llama-3.2-1b" / "llama_3_2_1b_lora_packing.json"
    )
    raw = json.loads(fixture.read_text())
    raw.pop("backend")
    raw["training"].update(training)
    return TrainingStepConfig.model_validate(raw)


@pytest.mark.parametrize(
    ("requested", "expected"),
    [(None, "absent"), (False, False), (True, True)],
    ids=["unset-keeps-automodel-default", "explicit-false-is-sent", "explicit-true-is-sent"],
)
def test_peft_forwards_use_memory_efficient_lora_only_when_set(requested: bool | None, expected: object) -> None:
    """Automodel defaults this to on, so an explicit False has to reach it to turn it off."""
    base = _lora_step_config()
    assert base.training.lora is not None
    lora = base.training.lora.model_copy(update={"use_memory_efficient_lora": requested})
    config = base.model_copy(update={"training": base.training.model_copy(update={"lora": lora})})
    cfg: dict[str, Any] = {}

    _build_peft(cfg, config)

    if expected == "absent":
        assert "use_memory_efficient_lora" not in cfg["peft"]
    else:
        assert cfg["peft"]["use_memory_efficient_lora"] is expected


@pytest.mark.parametrize(
    ("training_type", "has_peft"),
    [
        (TrainingType.SFT, True),
        (TrainingType.PARTIAL_SFT, True),
        (TrainingType.DISTILLATION, True),
        (TrainingType.PARTIAL_DISTILLATION, True),
        (TrainingType.DPO, False),
    ],
)
def test_peft_is_built_for_the_sft_and_distillation_types(training_type: TrainingType, has_peft: bool) -> None:
    cfg: dict[str, Any] = {}

    _build_peft(cfg, _lora_step_config(training_type=training_type.value))

    assert ("peft" in cfg) is has_peft


@pytest.mark.parametrize(
    ("wandb_block", "base_url"),
    [
        ({"project": "p", "settings": {"base_url": "https://wandb.internal"}}, "https://wandb.internal"),
        ({"project": "p"}, None),
    ],
    ids=["self-hosted", "cloud"],
)
def test_wandb_block_never_carries_settings(wandb_block: dict[str, Any], base_url: str | None) -> None:
    """Automodel passes its own ``settings=`` to ``wandb.init``, so a second one would be a TypeError."""
    cfg: dict[str, Any] = {}
    with (
        patch(f"{CONFIG_MODULE}.build_wandb_config", return_value=dict(wandb_block)),
        patch(f"{CONFIG_MODULE}.build_mlflow_config", return_value=None),
    ):
        _build_integrations(cfg, _lora_step_config(), MagicMock())

    assert cfg["wandb"] == {"project": "p"}
    assert cfg.get("_wandb_base_url") == base_url


@pytest.mark.parametrize(
    ("mtp", "expected"),
    [
        (None, {}),
        ({}, {}),
        ({"num_nextn_predict_layers": 2}, {"num_nextn_predict_layers": 2}),
        (
            {"num_nextn_predict_layers": 2, "use_repeated_layer": True, "loss_scaling_factor": 0.3},
            {"num_nextn_predict_layers": 2, "mtp_use_repeated_layer": True, "mtp_loss_scaling_factor": 0.3},
        ),
    ],
    ids=["no-mtp", "empty-mtp", "only-depth", "all-three"],
)
def test_base_model_forwards_only_the_mtp_fields_that_were_set(
    mtp: dict[str, Any] | None, expected: dict[str, Any]
) -> None:
    """Support differs per model, so an unset field must not reach one that rejects it."""
    cfg: dict[str, Any] = {}

    _build_base_model(cfg, _lora_step_config(mtp=mtp))

    mtp_keys = {"num_nextn_predict_layers", "mtp_use_repeated_layer", "mtp_loss_scaling_factor"}
    assert {k: v for k, v in cfg["model"].items() if k in mtp_keys} == expected


def _compile_causal_lm(config: TrainingStepConfig, tmp_path: Path) -> dict[str, Any]:
    prepared = PreparedDataset(
        merged_dir=tmp_path,
        train_file=tmp_path / "train.jsonl",
        validation_file=tmp_path / "validation.jsonl",
        train_samples=100,
        validation_samples=10,
    )

    def chat_datasets(cfg: dict[str, Any], *_: Any) -> None:
        cfg["dataset"] = {"_target_": "ChatDataset"}
        cfg["validation_dataset"] = {"_target_": "ChatDataset"}

    with (
        patch(f"{CONFIG_MODULE}.prepare_dataset", return_value=prepared),
        patch(f"{CONFIG_MODULE}.DatasetValidator"),
        patch(f"{CONFIG_MODULE}.estimate_dataset_sequence_lengths", return_value=None),
        patch(f"{CONFIG_MODULE}._configure_datasets", side_effect=chat_datasets),
        patch(f"{CONFIG_MODULE}._configure_moe_backend"),
        patch(f"{CONFIG_MODULE}.build_wandb_config", return_value=None),
        patch(f"{CONFIG_MODULE}.build_mlflow_config", return_value=None),
    ):
        return compile_automodel_config(config, tmp_path, MagicMock())


@pytest.mark.parametrize("tokenizer_backend", [None, "nemo_wrapped_auto"], ids=["unset", "requested"])
def test_causal_lm_writes_a_dataset_tokenizer_only_when_requested(
    tmp_path: Path, tokenizer_backend: str | None
) -> None:
    """Unset leaves Automodel's default tokenizer as before; the recipe reuses one tokenizer for validation."""
    config = _lora_step_config()
    config.model.tokenizer_backend = tokenizer_backend

    compiled = _compile_causal_lm(config, tmp_path)

    expected = (
        None
        if tokenizer_backend is None
        else {"pretrained_model_name_or_path": config.model.path, "tokenizer_backend": tokenizer_backend}
    )
    assert compiled["dataset"].get("tokenizer") == expected
    assert "tokenizer" not in compiled["validation_dataset"]


@pytest.mark.parametrize(
    ("freeze_modules", "unfreeze_modules", "expected"),
    [
        (None, None, None),
        (
            [ModuleSelectorConfig(glob="*.layers.0.*")],
            [ModuleSelectorConfig(path="lm_head")],
            {"freeze_modules": [{"glob": "*.layers.0.*"}], "unfreeze_modules": [{"path": "lm_head"}]},
        ),
    ],
    ids=["unset", "selectors"],
)
def test_causal_lm_freeze_config_carries_only_requested_selectors(
    tmp_path: Path,
    freeze_modules: list[ModuleSelectorConfig] | None,
    unfreeze_modules: list[ModuleSelectorConfig] | None,
    expected: dict[str, Any] | None,
) -> None:
    config = _lora_step_config()
    config.training.finetuning_type = FinetuningType.ALL_WEIGHTS
    config.training.lora = None
    config.training.freeze_modules = freeze_modules
    config.training.unfreeze_modules = unfreeze_modules

    compiled = _compile_causal_lm(config, tmp_path)

    assert compiled.get("freeze_config") == expected


@pytest.mark.parametrize("precision", [None, Precision.FP32], ids=["unset", "fp32"])
@pytest.mark.parametrize(
    "training_type",
    [TrainingType.SFT, TrainingType.PARTIAL_SFT, TrainingType.DISTILLATION, TrainingType.PARTIAL_DISTILLATION],
)
def test_full_weight_student_dtype_follows_precision(
    tmp_path: Path, training_type: TrainingType, precision: Precision | None
) -> None:
    """Like Automodel, load the weights in the checkpoint's dtype unless precision says otherwise."""
    config = _lora_step_config(training_type=training_type.value)
    config.training.finetuning_type = FinetuningType.ALL_WEIGHTS
    config.training.lora = None
    config.model.precision = precision
    if training_type.is_partial:
        config.training.freeze_modules = [ModuleSelectorConfig(glob="*")]
        config.training.unfreeze_modules = [ModuleSelectorConfig(path="model.layers.0.mlp")]

    with patch(f"{CONFIG_MODULE}._configure_kd"):
        compiled = _compile_causal_lm(config, tmp_path)

    assert compiled["model"]["torch_dtype"] == ("float32" if precision else "auto")


def test_fused_adam_options_reach_the_optimizer(tmp_path: Path) -> None:
    config = _lora_step_config()
    config.optimizer.optimizer_name = "FusedAdam"
    config.optimizer.fused_adam = FusedAdamOptions(master_weights=True, store_param_remainders=True, adam_w_mode=False)

    optimizer = _compile_causal_lm(config, tmp_path)["optimizer"]

    assert optimizer["_target_"].endswith("FusedAdam")
    assert optimizer["master_weights"] is True
    assert optimizer["store_param_remainders"] is True
    assert optimizer["adam_w_mode"] is False
    assert optimizer["lr"] == config.optimizer.learning_rate


def test_optimizer_without_fused_adam_options_adds_no_extra_arguments(tmp_path: Path) -> None:
    optimizer = _compile_causal_lm(_lora_step_config(), tmp_path)["optimizer"]

    assert set(optimizer) == {"_target_", "lr", "weight_decay", "betas", "eps"}


def test_compile_prepares_training_for_pause_and_resume(tmp_path: Path) -> None:
    """Resume restores the newest checkpoint, and the pause poller's signal makes Automodel checkpoint and stop."""
    fixture = Path(__file__).parents[3] / "contract" / "input_configs" / "llama-3.2-1b" / "llama_3_2_1b_lora.json"
    raw = json.loads(fixture.read_text())
    raw.pop("backend")
    config = TrainingStepConfig.model_validate(raw)
    prepared = PreparedDataset(
        merged_dir=tmp_path,
        train_file=tmp_path / "train.jsonl",
        validation_file=tmp_path / "validation.jsonl",
        train_samples=100,
        validation_samples=10,
    )

    with (
        patch(f"{CONFIG_MODULE}.prepare_dataset", return_value=prepared),
        patch(f"{CONFIG_MODULE}.DatasetValidator"),
        patch(f"{CONFIG_MODULE}.estimate_dataset_sequence_lengths", return_value=None),
        patch(f"{CONFIG_MODULE}._configure_datasets"),
        patch(f"{CONFIG_MODULE}._configure_moe_backend"),
        patch(f"{CONFIG_MODULE}.build_wandb_config", return_value=None),
        patch(f"{CONFIG_MODULE}.build_mlflow_config", return_value=None),
    ):
        compiled = compile_automodel_config(config, tmp_path, MagicMock())

    assert compiled["checkpoint"]["restore_from"] == "LATEST"
    assert compiled["step_scheduler"]["preemption_signal"] == "SIGUSR1"
    assert compiled["_pause_sentinel"] == str(tmp_path / "PAUSED")


def test_compile_uses_fallback_packing_factor_for_schedule(tmp_path: Path) -> None:
    fixture = (
        Path(__file__).parents[3] / "contract" / "input_configs" / "llama-3.2-1b" / "llama_3_2_1b_lora_packing.json"
    )
    raw = json.loads(fixture.read_text())
    raw.pop("backend")
    config = TrainingStepConfig.model_validate(raw)
    config.optimizer.warmup_steps = 50

    prepared = PreparedDataset(
        merged_dir=tmp_path,
        train_file=tmp_path / "train.jsonl",
        validation_file=tmp_path / "validation.jsonl",
        train_samples=100,
        validation_samples=10,
    )

    with (
        patch(f"{CONFIG_MODULE}.prepare_dataset", return_value=prepared),
        patch(f"{CONFIG_MODULE}.DatasetValidator"),
        patch(f"{CONFIG_MODULE}.estimate_dataset_sequence_lengths", return_value=None),
        patch(f"{CONFIG_MODULE}._configure_datasets"),
        patch(f"{CONFIG_MODULE}._configure_moe_backend"),
        patch(f"{CONFIG_MODULE}.build_wandb_config", return_value=None),
        patch(f"{CONFIG_MODULE}.build_mlflow_config", return_value=None),
    ):
        compiled = compile_automodel_config(config, tmp_path, MagicMock())

    assert compiled["packed_sequence"]["packed_sequence_size"] == 2048
    assert compiled["step_scheduler"]["max_steps"] == 2
    assert compiled["step_scheduler"]["val_every_steps"] == 1
    assert compiled["lr_scheduler"]["lr_warmup_steps"] == 1


def test_compile_counts_packs_for_a_caller_pinned_pack_size(tmp_path: Path) -> None:
    """A pinned size keeps its length but the schedule still counts packs, not raw samples.

    Automodel caps its LR decay at the real packed step count and asserts warmup < decay,
    so a warmup clamped against the unpacked count (13 steps here) would fail at startup.
    """
    from nhx.automodel.tasks.training.sequence_packing import PackingEstimate

    fixture = (
        Path(__file__).parents[3] / "contract" / "input_configs" / "llama-3.2-1b" / "llama_3_2_1b_lora_packing.json"
    )
    raw = json.loads(fixture.read_text())
    raw.pop("backend")
    config = TrainingStepConfig.model_validate(raw)
    config.batch.packed_sequence_size = 1024
    config.optimizer.warmup_steps = 10

    prepared = PreparedDataset(
        merged_dir=tmp_path,
        train_file=tmp_path / "train.jsonl",
        validation_file=tmp_path / "validation.jsonl",
        train_samples=100,
        validation_samples=10,
    )
    estimate = PackingEstimate(
        pack_size=2048, avg_seq_length=256, max_seq_length=900, packing_factor=8.0, samples_analyzed=100
    )

    with (
        patch(f"{CONFIG_MODULE}.prepare_dataset", return_value=prepared),
        patch(f"{CONFIG_MODULE}.DatasetValidator"),
        patch(f"{CONFIG_MODULE}.estimate_dataset_sequence_lengths", return_value=estimate),
        patch(f"{CONFIG_MODULE}._configure_datasets"),
        patch(f"{CONFIG_MODULE}._configure_moe_backend"),
        patch(f"{CONFIG_MODULE}.build_wandb_config", return_value=None),
        patch(f"{CONFIG_MODULE}.build_mlflow_config", return_value=None),
    ):
        compiled = compile_automodel_config(config, tmp_path, MagicMock())

    # 1024 / 256 = 4 samples per pack -> ceil(100 / (8 * 4)) = 4 steps.
    assert compiled["packed_sequence"]["packed_sequence_size"] == 1024
    assert compiled["step_scheduler"]["max_steps"] == 4
    assert compiled["lr_scheduler"]["lr_warmup_steps"] == 3


def test_the_reporting_block_reaches_the_recipe_config(tmp_path: Path) -> None:
    """The compiler writes what AutomodelRecipeWrapper reads, under the same key.

    The recipe config file is the only channel from the compiled job to the
    training process, and `_progress_reporting` is ours rather than the recipe's,
    so nothing upstream validates it. Both sides were separately covered --
    test_finetune.py exercises the reader against a hand-built block -- and that
    is exactly the arrangement where a rename passes every test and the run
    quietly reports at the default forever. This is the test that fails.
    """
    from nhx.customization_common.training.reporting import ProgressReportingConfig

    fixture = (
        Path(__file__).parents[3] / "contract" / "input_configs" / "llama-3.2-1b" / "llama_3_2_1b_lora_packing.json"
    )
    raw = json.loads(fixture.read_text())
    raw.pop("backend")
    config = TrainingStepConfig.model_validate(raw)
    config.schedule.progress_reporting = ProgressReportingConfig(
        time_series_metrics=["*_loss"], min_report_interval_seconds=30
    )

    prepared = PreparedDataset(
        merged_dir=tmp_path,
        train_file=tmp_path / "train.jsonl",
        validation_file=tmp_path / "validation.jsonl",
        train_samples=100,
        validation_samples=10,
    )

    with (
        patch(f"{CONFIG_MODULE}.prepare_dataset", return_value=prepared),
        patch(f"{CONFIG_MODULE}.DatasetValidator"),
        patch(f"{CONFIG_MODULE}.estimate_dataset_sequence_lengths", return_value=None),
        patch(f"{CONFIG_MODULE}._configure_datasets"),
        patch(f"{CONFIG_MODULE}._configure_moe_backend"),
        patch(f"{CONFIG_MODULE}.build_wandb_config", return_value=None),
        patch(f"{CONFIG_MODULE}.build_mlflow_config", return_value=None),
    ):
        compiled = compile_automodel_config(config, tmp_path, MagicMock())

    # Exact equality, not a subset check: the reader in test_finetune.py is written
    # against this literal shape, so a key renamed or dropped on either side breaks
    # one of the two. A subset check here would let the writer grow a key the reader
    # never looks at, which is the same silence in a different place.
    assert compiled["_progress_reporting"] == {
        "time_series_metrics": ["*_loss"],
        "min_report_interval_seconds": 30,
    }
    assert compiled["_recipe"] == "sft"


@pytest.mark.parametrize(
    ("base_config", "classifier_head", "torch_dtype"),
    [
        ({"model_type": "llama_bidirec", "architectures": ["LlamaBidirectionalModel"]}, True, "auto"),
        (
            {"model_type": "qwen3", "architectures": ["Qwen3ForCausalLM"], "torch_dtype": "bfloat16"},
            False,
            "bfloat16",
        ),
        (
            {"model_type": "qwen3", "architectures": ["Qwen3ForSequenceClassification"], "torch_dtype": "bfloat16"},
            True,
            "auto",
        ),
    ],
    ids=["classifier-head", "qwen3-causal-reranker", "qwen3-converted-classifier"],
)
def test_compile_cross_encoder_recipe_selects_cross_encoder_model(
    tmp_path: Path, base_config: dict[str, Any], classifier_head: bool, torch_dtype: str
) -> None:
    """A Qwen3 causal LM scores by its yes/no logits; Automodel rejects classifier options for it.

    Its loader also cannot resolve torch_dtype "auto", so it gets the checkpoint's own dtype.
    """
    fixture = Path(__file__).parents[3] / "contract" / "input_configs" / "embed-1b" / "embed_1b_full_sft.json"
    raw = json.loads(fixture.read_text())
    raw.pop("backend")
    base = tmp_path / "base"
    base.mkdir()
    (base / "config.json").write_text(json.dumps(base_config))
    raw["model"]["path"] = str(base)
    config = TrainingStepConfig.model_validate(raw)
    config.training.recipe = TrainingRecipe.CROSS_ENCODER

    prepared = PreparedDataset(
        merged_dir=tmp_path,
        train_file=tmp_path / "train.jsonl",
        validation_file=tmp_path / "validation.jsonl",
        train_samples=100,
        validation_samples=10,
    )

    with (
        patch(f"{CONFIG_MODULE}.prepare_dataset", return_value=prepared),
        patch(f"{CONFIG_MODULE}.DatasetValidator"),
        patch(f"{CONFIG_MODULE}._configure_datasets"),
        patch(f"{CONFIG_MODULE}.build_wandb_config", return_value=None),
        patch(f"{CONFIG_MODULE}.build_mlflow_config", return_value=None),
    ):
        compiled = compile_automodel_config(config, tmp_path, MagicMock())

    assert compiled["model"]["_target_"].endswith("NeMoAutoModelCrossEncoder.from_pretrained")
    assert compiled["model"]["num_labels"] == 1
    assert ("pooling" in compiled["model"]) is classifier_head
    assert ("temperature" in compiled["model"]) is classifier_head
    assert compiled["model"]["torch_dtype"] == torch_dtype
    assert compiled["temperature"] == 1.0
    assert compiled["_recipe"] == "cross_encoder"
    assert "loss_fn" not in compiled


def _embed_training_config(tmp_path: Path, **overrides: Any) -> tuple[TrainingStepConfig, PreparedDataset]:
    fixture = Path(__file__).parents[3] / "contract" / "input_configs" / "embed-1b" / "embed_1b_full_sft.json"
    raw = json.loads(fixture.read_text())
    raw.pop("backend")
    config = TrainingStepConfig.model_validate(raw)
    for key, value in overrides.items():
        setattr(config, key, value)
    prepared = PreparedDataset(
        merged_dir=tmp_path,
        train_file=tmp_path / "train.jsonl",
        validation_file=tmp_path / "validation.jsonl",
        train_samples=100,
        validation_samples=10,
    )
    return config, prepared


def _compile_retrieval(config: TrainingStepConfig, tmp_path: Path, prepared: PreparedDataset) -> dict[str, Any]:
    with (
        patch(f"{CONFIG_MODULE}.prepare_dataset", return_value=prepared),
        patch(f"{CONFIG_MODULE}.DatasetValidator"),
        patch(f"{CONFIG_MODULE}._configure_datasets"),
        patch(f"{CONFIG_MODULE}.build_wandb_config", return_value=None),
        patch(f"{CONFIG_MODULE}.build_mlflow_config", return_value=None),
    ):
        return compile_automodel_config(config, tmp_path, MagicMock())


def test_auto_recipe_maps_cross_encoder_head_to_cross_encoder_model(tmp_path: Path) -> None:
    config, prepared = _embed_training_config(tmp_path)
    config.training.recipe = TrainingRecipe.AUTO
    config.model.is_embedding_model = False
    config.model.checkpoint_head_type = "cross_encoder"

    compiled = _compile_retrieval(config, tmp_path, prepared)

    assert resolve_compiled_recipe(config) == TrainingRecipe.CROSS_ENCODER
    assert compiled["_recipe"] == "cross_encoder"
    assert compiled["model"]["_target_"].endswith("NeMoAutoModelCrossEncoder.from_pretrained")
    assert compiled["optimizer"]["_target_"] == "transformer_engine.pytorch.optimizers.fused_adam.FusedAdam"
    assert compiled["model"]["attn_implementation"] == "sdpa"


def test_auto_recipe_causal_lm_head_ignores_stale_embedding_alias(tmp_path: Path) -> None:
    config, _ = _embed_training_config(tmp_path)
    config.training.recipe = TrainingRecipe.AUTO
    config.model.is_embedding_model = True
    config.model.checkpoint_head_type = "causal_lm"

    assert resolve_compiled_recipe(config) == TrainingRecipe.SFT


def test_auto_recipe_prefers_cross_encoder_head_over_stale_embedding_alias(tmp_path: Path) -> None:
    config, prepared = _embed_training_config(tmp_path)
    config.training.recipe = TrainingRecipe.AUTO
    config.model.is_embedding_model = True
    config.model.checkpoint_head_type = "cross_encoder"

    compiled = _compile_retrieval(config, tmp_path, prepared)

    assert resolve_compiled_recipe(config) == TrainingRecipe.CROSS_ENCODER
    assert compiled["_recipe"] == "cross_encoder"
    assert compiled["model"]["_target_"].endswith("NeMoAutoModelCrossEncoder.from_pretrained")


def test_bi_encoder_compile_uses_fused_adam_and_job_retrieval_config(tmp_path: Path) -> None:
    config, prepared = _embed_training_config(
        tmp_path,
        retrieval=RetrievalConfig(query_prefix="query: ", passage_prefix="passage: ", train_n_passages=6),
    )
    config.training.recipe = TrainingRecipe.BI_ENCODER

    compiled = _compile_retrieval(config, tmp_path, prepared)

    assert compiled["optimizer"]["_target_"] == "transformer_engine.pytorch.optimizers.fused_adam.FusedAdam"
    assert compiled["model"]["attn_implementation"] == "sdpa"
    assert compiled["model"]["_target_"].endswith("NeMoAutoModelBiEncoder.from_pretrained")
    assert compiled["_recipe"] == "bi_encoder"


@pytest.mark.parametrize(
    ("recipe", "tokenizer_backend", "temperature", "expected_backend", "expected_temperature"),
    [
        (TrainingRecipe.BI_ENCODER, None, None, "nemo_wrapped_auto", 0.02),
        (TrainingRecipe.CROSS_ENCODER, None, None, "nemo_wrapped_auto", 1.0),
        (TrainingRecipe.CROSS_ENCODER, "nemo_auto", 0.3, "nemo_auto", 0.3),
    ],
    ids=["bi-encoder-defaults", "cross-encoder-defaults", "explicit-values"],
)
def test_retrieval_compile_tokenizer_backend_and_temperature(
    tmp_path: Path,
    recipe: TrainingRecipe,
    tokenizer_backend: str | None,
    temperature: float | None,
    expected_backend: str,
    expected_temperature: float,
) -> None:
    """Unset, retrieval loads the checkpoint's Hugging Face tokenizer, the one NIM and vLLM serve with."""
    config, prepared = _embed_training_config(tmp_path, retrieval=RetrievalConfig(temperature=temperature))
    config.training.recipe = recipe
    config.model.tokenizer_backend = tokenizer_backend

    compiled = _compile_retrieval(config, tmp_path, prepared)

    assert compiled["tokenizer"]["tokenizer_backend"] == expected_backend
    assert compiled["temperature"] == expected_temperature


@pytest.mark.parametrize("requested", [False, True])
def test_bi_encoder_compile_forwards_distributed_inbatch_negative(tmp_path: Path, requested: bool) -> None:
    config, prepared = _embed_training_config(
        tmp_path,
        retrieval=RetrievalConfig(do_distributed_inbatch_negative=requested),
    )
    config.training.recipe = TrainingRecipe.BI_ENCODER

    compiled = _compile_retrieval(config, tmp_path, prepared)

    # Emitted either way: the trainer reads the attribute off the model, so
    # writing it explicitly keeps the objective readable in the compiled config
    # rather than leaving it to the upstream default.
    assert compiled["model"]["do_distributed_inbatch_negative"] is requested


@pytest.mark.parametrize(
    ("retrieval", "automodel_answer", "expected"),
    [
        (RetrievalConfig(), ("last", False), ("last", False)),
        (RetrievalConfig(pooling="cls", normalize=True), ("cls", True), ("cls", True)),
        (RetrievalConfig(), ("weighted_avg", True), "Set training.retrieval.pooling"),
    ],
    ids=["base-choice", "job-values", "pooling-it-cannot-declare"],
)
def test_bi_encoder_compile_takes_pooling_from_automodel(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    retrieval: RetrievalConfig,
    automodel_answer: tuple[str, bool],
    expected: tuple[str, bool] | str,
) -> None:
    """Automodel picks the pooling from the job's values and the base; Helix sends it explicitly.

    How Automodel reads the base's files is covered against the real Automodel in tests/smoke_gpu.
    """
    asked: list[tuple[str, str | None, bool | None]] = []

    def automodel(model_path: str, pooling: str | None, normalize: bool | None) -> tuple[str, bool]:
        asked.append((model_path, pooling, normalize))
        return automodel_answer

    monkeypatch.setattr("nhx.automodel.tasks.training.backends.checkpoints._automodel_bi_encoder_pooling", automodel)
    config, prepared = _embed_training_config(tmp_path, retrieval=retrieval)
    config.training.recipe = TrainingRecipe.BI_ENCODER

    if isinstance(expected, str):
        with pytest.raises(ValueError, match=expected):
            _compile_retrieval(config, tmp_path, prepared)
        return
    compiled = _compile_retrieval(config, tmp_path, prepared)

    assert asked == [(config.model.path, retrieval.pooling, retrieval.normalize)]
    assert (compiled["model"]["pooling"], compiled["model"]["l2_normalize"]) == expected


def test_cross_encoder_compile_omits_distributed_inbatch_negative(tmp_path: Path) -> None:
    config, prepared = _embed_training_config(
        tmp_path,
        retrieval=RetrievalConfig(do_distributed_inbatch_negative=True),
    )
    config.training.recipe = TrainingRecipe.CROSS_ENCODER

    compiled = _compile_retrieval(config, tmp_path, prepared)

    assert "do_distributed_inbatch_negative" not in compiled["model"]


@pytest.mark.parametrize("recipe", [TrainingRecipe.BI_ENCODER, TrainingRecipe.CROSS_ENCODER])
@pytest.mark.parametrize("shuffle", [False, True])
def test_retrieval_dataset_honors_dataset_shuffle(
    tmp_path: Path, mock_customizer_config: MagicMock, recipe: TrainingRecipe, shuffle: bool
) -> None:
    """Automodel reorders once in the dataset and again per epoch in the loader; both follow the flag."""
    train_file = tmp_path / "train.jsonl"
    train_file.write_text('{"query":"q","pos_doc":"p","neg_doc":["n"]}\n')
    mock_customizer_config.dataset.shuffle = shuffle
    cfg: dict[str, Any] = {}

    _configure_retrieval_dataset(
        cfg,
        mock_customizer_config,
        train_file,
        tmp_path / "validation.jsonl",
        seed=42,
        retrieval_config=RetrievalConfig(),
        recipe=recipe,
    )

    assert cfg["dataloader"]["dataset"]["do_shuffle"] is shuffle
    assert cfg["dataloader"]["shuffle"] is shuffle


@pytest.mark.parametrize(
    ("optimizer_name", "recipe", "expected_target"),
    [
        ("auto", TrainingRecipe.SFT, "torch.optim.Adam"),
        (
            "auto",
            TrainingRecipe.BI_ENCODER,
            "transformer_engine.pytorch.optimizers.fused_adam.FusedAdam",
        ),
        ("Adam", TrainingRecipe.BI_ENCODER, "torch.optim.Adam"),
        ("AdamW", TrainingRecipe.CROSS_ENCODER, "torch.optim.AdamW"),
        (
            "FusedAdam",
            TrainingRecipe.SFT,
            "transformer_engine.pytorch.optimizers.fused_adam.FusedAdam",
        ),
    ],
)
def test_optimizer_selection_is_explicit_after_auto_resolution(
    optimizer_name: str,
    recipe: TrainingRecipe,
    expected_target: str,
) -> None:
    config = MagicMock()
    config.optimizer.optimizer_name = optimizer_name

    assert _resolve_optimizer_target(config, recipe) == expected_target


class TestBackendSettings:
    """`training.backend` is typed, and only explicitly set fields reach the recipe."""

    @staticmethod
    def _explicit(backend: Any) -> dict[str, Any]:
        from nhx.automodel.tasks.training.backends.config import _explicit_backend_settings

        cfg = MagicMock()
        cfg.training.backend = backend
        return _explicit_backend_settings(cfg)

    def test_unset_fields_are_not_forwarded(self) -> None:
        """Automodel picks backend defaults from the node's hardware; ours would override blindly."""
        from nhx.automodel.app.jobs.training.schemas import BackendConfig

        explicit = self._explicit(BackendConfig(experts="gmm"))

        assert explicit == {"experts": "gmm"}

    def test_no_backend_block_yields_nothing(self) -> None:
        assert self._explicit(None) == {}

    def test_false_is_forwarded_but_none_is_not(self) -> None:
        """False is a deliberate choice; only None means "unset"."""
        from nhx.automodel.app.jobs.training.schemas import BackendConfig

        explicit = self._explicit(BackendConfig(rope_fusion=False))

        assert explicit == {"rope_fusion": False}


def _vision_training_config(
    tmp_path: Path,
    rows: list[dict[str, Any]],
    has_vision_tower: bool = True,
    has_audio_tower: bool = False,
    num_experts: int | None = None,
    num_nextn_predict_layers: int | None = None,
    checkpoint_model_name: str | None = None,
    gpus_per_node: int = 1,
) -> TrainingStepConfig:
    dataset = tmp_path / "data"
    dataset.mkdir()
    payload = "".join(json.dumps(row) + "\n" for row in rows)
    (dataset / "training.jsonl").write_text(payload, encoding="utf-8")
    (dataset / "validation.jsonl").write_text(payload, encoding="utf-8")
    fixture = Path(__file__).parents[3] / "contract" / "input_configs" / "llama-3.2-1b" / "llama_3_2_1b_lora.json"
    raw = json.loads(fixture.read_text())
    raw.pop("backend")
    raw["model"]["path"] = str(tmp_path / "model")
    raw["dataset"]["path"] = str(dataset)
    raw["parallelism"]["num_gpus_per_node"] = gpus_per_node
    config = TrainingStepConfig.model_validate(raw)
    config.model.has_vision_tower = has_vision_tower
    config.model.has_audio_tower = has_audio_tower
    config.model.num_experts = num_experts
    config.model.num_nextn_predict_layers = num_nextn_predict_layers
    config.model.checkpoint_model_name = checkpoint_model_name
    return config


def test_the_missing_transformers_stand_in_is_a_finite_config() -> None:
    config = _AutoConfig.from_pretrained("meta-llama/Llama-3.2-1B")

    assert config.text_config is None
    assert config.thinker_config is None
    assert config.language_config is None
    assert config.llm_config is None


def _compile_vision(config: TrainingStepConfig, tmp_path: Path) -> dict[str, Any]:
    with (
        patch(f"{CONFIG_MODULE}.build_wandb_config", return_value=None),
        patch(f"{CONFIG_MODULE}.build_mlflow_config", return_value=None),
        patch("transformers.AutoConfig.from_pretrained", return_value=_hf_config()),
    ):
        return compile_automodel_config(config, tmp_path / "work", MagicMock())


def test_a_vision_checkpoint_compiles_the_vlm_recipe(tmp_path: Path) -> None:
    """Text and image rows share FinetuneRecipeForVLM. The causal-LM class cannot load this checkpoint."""
    from nhx.automodel.tasks.training.backends.vlm import make_conversation_dataset

    image = {"type": "image_url", "image_url": {"url": "receipt.png"}}
    rows = [
        {
            "messages": [
                {"role": "user", "content": [image, {"type": "text", "text": "read this"}]},
                {"role": "assistant", "content": "total 12"},
            ]
        },
        {
            "messages": [
                {"role": "user", "content": "hello"},
                {"role": "assistant", "content": "hi"},
            ]
        },
    ]
    config = _vision_training_config(tmp_path, rows)
    (tmp_path / "data" / "receipt.png").write_bytes(b"png")
    config.model.chat_template = "vision-template"
    compiled = _compile_vision(config, tmp_path)

    assert compiled["_recipe"] == "vlm_sft"
    assert compiled["model"]["_target_"] == "nemo_automodel.NeMoAutoModelForImageTextToText.from_pretrained"
    assert compiled["processor"]["_target_"] == "transformers.AutoProcessor.from_pretrained"
    assert compiled["dataset"]["chat_template"] == "vision-template"
    assert compiled["validation_dataset"]["chat_template"] == "vision-template"
    assert compiled["_resolved_chat_template"] == "vision-template"
    # Automodel rejects any freeze_config key outside its own option set.
    assert compiled["freeze_config"] == {"freeze_vision_tower": True, "freeze_language_model": False}
    assert compiled["distributed"]["ep_size"] == 1
    assert "num_nextn_predict_layers" not in compiled["model"]
    assert compiled["peft"]["exclude_modules"] == [
        "*vision*",
        "*visual*",
        "*image_encoder*",
        "*multi_modal_projector*",
        "*audio*",
        "*sound*",
        "*mlp1*",
        "*lm_head*",
    ]
    assert "target_modules" not in compiled["peft"]
    assert "collate_fn" not in compiled["dataloader"]
    assert compiled["dataset"]["max_length"] == config.model.max_seq_length
    assert compiled["validation_dataset"]["max_length"] == config.model.max_seq_length

    train_rows = [
        json.loads(line)
        for line in Path(compiled["dataset"]["path_or_dataset"]).read_text(encoding="utf-8").splitlines()
    ]
    image_part = train_rows[0]["conversation"][0]["content"][0]
    assert image_part == {"type": "image", "image": str(tmp_path / "data" / "receipt.png")}
    assert train_rows[0]["conversation"][0]["content"][1] == {"type": "text", "text": "read this"}
    assert train_rows[1]["conversation"][0]["content"] == [{"type": "text", "text": "hello"}]

    loaded = make_conversation_dataset(compiled["dataset"]["path_or_dataset"])
    assert loaded[0]["conversation"][0]["content"][0]["type"] == "image"
    assert loaded[1]["conversation"][0]["content"] == [{"type": "text", "text": "hello"}]


def test_processor_kwargs_reach_the_vision_processor(tmp_path: Path) -> None:
    rows = [{"prompt": "say hi", "completion": "hi"}]
    config = _vision_training_config(tmp_path, rows)
    config.model.processor_kwargs = {"min_num_patches": 256, "max_num_patches": 2304}

    compiled = _compile_vision(config, tmp_path)

    assert compiled["processor"]["max_num_patches"] == 2304
    assert compiled["processor"]["min_num_patches"] == 256
    assert "size" not in compiled["processor"]


def test_processor_arguments_cannot_change_what_is_loaded(tmp_path: Path) -> None:
    rows = [{"prompt": "say hi", "completion": "hi"}]
    config = _vision_training_config(tmp_path, rows)
    config.model.processor_kwargs = {
        "trust_remote_code": True,
        "pretrained_model_name_or_path": "/elsewhere",
        "_target_": "x.y",
    }

    processor = _compile_vision(config, tmp_path)["processor"]

    assert processor["trust_remote_code"] is False
    assert processor["pretrained_model_name_or_path"] != "/elsewhere"
    assert processor["_target_"] == "transformers.AutoProcessor.from_pretrained"


def test_a_caller_exclude_keeps_the_vision_patterns(tmp_path: Path) -> None:
    """`*.out_proj` must not replace the compiler's vision-tower freeze."""
    rows = [{"prompt": "say hi", "completion": "hi"}]
    config = _vision_training_config(tmp_path, rows)
    assert config.training.lora is not None
    config.training.lora.exclude_modules = ["*.out_proj"]

    compiled = _compile_vision(config, tmp_path)

    assert compiled["peft"]["exclude_modules"] == [
        "*vision*",
        "*visual*",
        "*image_encoder*",
        "*multi_modal_projector*",
        "*audio*",
        "*sound*",
        "*mlp1*",
        "*lm_head*",
        "*.out_proj",
    ]
    assert "target_modules" not in compiled["peft"]


def test_nemotron_h_vision_excludes_mamba_out_proj_when_unset(tmp_path: Path) -> None:
    rows = [{"prompt": "say hi", "completion": "hi"}]
    config = _vision_training_config(tmp_path, rows, checkpoint_model_name="NemotronH_Omni_Reasoning_V3")

    compiled = _compile_vision(config, tmp_path)

    assert compiled["peft"]["exclude_modules"][-1] == "*.out_proj"


def test_a_named_target_list_is_not_replaced_on_a_vision_checkpoint(tmp_path: Path) -> None:
    rows = [{"prompt": "say hi", "completion": "hi"}]
    config = _vision_training_config(tmp_path, rows)
    assert config.training.lora is not None
    config.training.lora.target_modules = ["*.q_proj"]

    compiled = _compile_vision(config, tmp_path)

    assert compiled["peft"]["target_modules"] == ["*.q_proj"]
    assert "exclude_modules" not in compiled["peft"]


def test_vlm_module_selectors_layer_over_the_frozen_vision_tower(tmp_path: Path) -> None:
    """Automodel applies the booleans, then freeze_modules, then unfreeze_modules, which wins."""
    rows = [{"messages": [{"role": "user", "content": "hello"}, {"role": "assistant", "content": "hi"}]}]
    config = _vision_training_config(tmp_path, rows)
    config.training.finetuning_type = FinetuningType.ALL_WEIGHTS
    config.training.lora = None
    config.training.unfreeze_modules = [ModuleSelectorConfig(path="model.multi_modal_projector")]

    compiled = _compile_vision(config, tmp_path)

    assert compiled["freeze_config"] == {
        "freeze_vision_tower": True,
        "freeze_language_model": False,
        "unfreeze_modules": [{"path": "model.multi_modal_projector"}],
    }


def test_prompt_completion_on_a_vision_checkpoint_is_still_the_vlm_recipe(tmp_path: Path) -> None:
    from nhx.automodel.tasks.training.backends.vlm import make_conversation_dataset

    rows = [{"prompt": "say hi", "completion": "hi"}]
    compiled = _compile_vision(_vision_training_config(tmp_path, rows), tmp_path)

    assert compiled["_recipe"] == "vlm_sft"
    loaded = make_conversation_dataset(compiled["dataset"]["path_or_dataset"])
    assert loaded[0]["conversation"][0]["content"] == [{"type": "text", "text": "say hi"}]
    assert loaded[0]["conversation"][1]["content"] == [{"type": "text", "text": "hi"}]


def test_a_data_url_is_decoded_next_to_the_workspace(tmp_path: Path) -> None:
    import base64

    raw = b"\x89PNG\r\n"
    url = "data:image/png;base64," + base64.b64encode(raw).decode("ascii")
    rows = [
        {
            "messages": [
                {"role": "user", "content": [{"type": "image_url", "image_url": {"url": url}}]},
                {"role": "assistant", "content": "a"},
            ]
        }
    ]
    compiled = _compile_vision(_vision_training_config(tmp_path, rows), tmp_path)
    image = json.loads(Path(compiled["dataset"]["path_or_dataset"]).read_text(encoding="utf-8").splitlines()[0])
    path = Path(image["conversation"][0]["content"][0]["image"])

    assert path.is_file()
    assert path.read_bytes() == raw
    assert path.parent == (tmp_path / "work" / "dataset" / "images").resolve()


def test_a_text_checkpoint_rejects_an_image_row(tmp_path: Path) -> None:
    from nhx.automodel.tasks.training.datasets.preparation import DatasetFormatError

    rows = [
        {
            "messages": [
                {"role": "user", "content": [{"type": "image_url", "image_url": {"url": "a.png"}}]},
                {"role": "assistant", "content": "a"},
            ]
        }
    ]
    config = _vision_training_config(tmp_path, rows, has_vision_tower=False)

    with pytest.raises(DatasetFormatError, match="image row"):
        _compile_vision(config, tmp_path)


def test_omni_experts_are_read_from_the_nested_config(tmp_path: Path) -> None:
    rows = [{"prompt": "q", "completion": "a"}]
    config = _vision_training_config(
        tmp_path,
        rows,
        has_audio_tower=True,
        num_experts=16,
        num_nextn_predict_layers=1,
        checkpoint_model_name="NemotronH_Omni",
        gpus_per_node=4,
    )

    with patch(MODEL_REGISTRY_PATCH) as registry:
        registry.model_arch_name_to_cls = {"NemotronH_Omni": object()}
        compiled = _compile_vision(config, tmp_path)

    assert compiled["distributed"]["ep_size"] == 4
    assert compiled["model"]["num_nextn_predict_layers"] == 0
    assert compiled["freeze_config"] == {
        "freeze_vision_tower": True,
        "freeze_language_model": False,
        "freeze_audio_tower": True,
    }
    assert compiled["model"]["backend"]["dispatcher"] == "torch"


_MASKED_CE = "nemo_automodel.components.loss.masked_ce.MaskedCrossEntropy"
_FUSED_LINEAR_CE = "nemo_automodel.components.loss.linear_ce.FusedLinearCrossEntropy"
_VISION_ROWS = [{"messages": [{"role": "user", "content": "hello"}, {"role": "assistant", "content": "hi"}]}]


def test_the_loss_is_masked_cross_entropy_unless_the_fused_loss_is_requested(tmp_path: Path) -> None:
    llm = _compile_causal_lm(_lora_step_config(), tmp_path)
    vlm = _compile_vision(_vision_training_config(tmp_path, _VISION_ROWS), tmp_path)

    assert llm["loss_fn"] == {"_target_": _MASKED_CE}
    assert vlm["loss_fn"] == {"_target_": _MASKED_CE}
    assert "output_hidden_states" not in llm["model"]


@pytest.mark.parametrize("precision", [Precision.BF16, Precision.FP16])
def test_the_fused_loss_replaces_masked_cross_entropy_for_a_text_model(tmp_path: Path, precision: Precision) -> None:
    config = _lora_step_config(fused_linear_cross_entropy=True)
    config.model.precision = precision

    compiled = _compile_causal_lm(config, tmp_path)

    assert compiled["loss_fn"] == {"_target_": _FUSED_LINEAR_CE}
    assert compiled["model"]["output_hidden_states"] is True


def test_the_fused_loss_leaves_a_vision_model_config_alone(tmp_path: Path) -> None:
    """The recipe requests hidden states itself, and `text_config` is not on every VLM config."""
    config = _vision_training_config(tmp_path, _VISION_ROWS)
    config.training.fused_linear_cross_entropy = True
    config.model.precision = Precision.BF16

    compiled = _compile_vision(config, tmp_path)

    assert compiled["loss_fn"] == {"_target_": _FUSED_LINEAR_CE}
    assert "output_hidden_states" not in compiled["model"]
    assert "text_config" not in compiled["model"]


def test_the_fused_loss_rejects_explicit_fp32(tmp_path: Path) -> None:
    config = _lora_step_config(fused_linear_cross_entropy=True)
    config.model.precision = Precision.FP32

    with pytest.raises(ValueError, match="bf16 or fp16"):
        _compile_causal_lm(config, tmp_path)


@pytest.mark.parametrize(("declared", "accepted"), [("float32", False), ("bfloat16", True), ("float16", True)], ids=str)
def test_the_fused_loss_follows_the_checkpoint_dtype_when_precision_is_unset(
    tmp_path: Path, declared: str, accepted: bool
) -> None:
    model_dir = tmp_path / "model"
    model_dir.mkdir()
    (model_dir / "config.json").write_text(json.dumps({"torch_dtype": declared}), encoding="utf-8")
    config = _lora_step_config(fused_linear_cross_entropy=True)
    config.model.path = str(model_dir)
    config.model.precision = None

    if accepted:
        assert _compile_causal_lm(config, tmp_path)["loss_fn"] == {"_target_": _FUSED_LINEAR_CE}
    else:
        with pytest.raises(ValueError, match="loads as float32"):
            _compile_causal_lm(config, tmp_path)


def _fused_config_for_checkpoint(tmp_path: Path, checkpoint_config: dict[str, object]) -> TrainingStepConfig:
    model_dir = tmp_path / "model"
    model_dir.mkdir(exist_ok=True)
    (model_dir / "config.json").write_text(json.dumps(checkpoint_config), encoding="utf-8")
    config = _lora_step_config(fused_linear_cross_entropy=True)
    config.model.path = str(model_dir)
    config.model.precision = Precision.BF16
    return config


@pytest.mark.parametrize(
    "checkpoint_config",
    [
        {"final_logit_softcapping": 30.0},
        {"text_config": {"final_logit_softcapping": 30.0}},
        {"final_logit_softcapping": 50.0, "text_config": {"final_logit_softcapping": 30.0}},
    ],
    ids=["top-level", "text_config", "text_config-wins"],
)
def test_the_fused_loss_forwards_the_checkpoint_logit_softcap(
    tmp_path: Path, checkpoint_config: dict[str, object]
) -> None:
    """The fused loss skips the model's softcap, which Gemma-style heads apply after the projection."""
    compiled = _compile_causal_lm(_fused_config_for_checkpoint(tmp_path, checkpoint_config), tmp_path)

    assert compiled["loss_fn"] == {"_target_": _FUSED_LINEAR_CE, "logit_softcapping": 30.0}


@pytest.mark.parametrize("checkpoint_config", [{}, {"final_logit_softcapping": None}, {"final_logit_softcapping": 0}])
def test_the_fused_loss_sets_no_softcap_when_the_checkpoint_has_none(
    tmp_path: Path, checkpoint_config: dict[str, object]
) -> None:
    compiled = _compile_causal_lm(_fused_config_for_checkpoint(tmp_path, checkpoint_config), tmp_path)

    assert compiled["loss_fn"] == {"_target_": _FUSED_LINEAR_CE}


@pytest.mark.parametrize(
    ("checkpoint_config", "key"),
    [
        ({"logits_scaling": 8.0}, "logits_scaling"),
        ({"logit_scale": 0.0625}, "logit_scale"),
        ({"text_config": {"output_multiplier": 2.0}}, "output_multiplier"),
    ],
)
def test_the_fused_loss_rejects_a_checkpoint_that_rescales_the_logits(
    tmp_path: Path, checkpoint_config: dict[str, object], key: str
) -> None:
    with pytest.raises(ValueError, match=f"logit rescaling.*{key}"):
        _compile_causal_lm(_fused_config_for_checkpoint(tmp_path, checkpoint_config), tmp_path)


def test_the_fused_loss_accepts_a_neutral_logit_rescaling(tmp_path: Path) -> None:
    config = _fused_config_for_checkpoint(tmp_path, {"logits_scaling": 1.0, "logit_scale": 1})

    assert _compile_causal_lm(config, tmp_path)["loss_fn"] == {"_target_": _FUSED_LINEAR_CE}
