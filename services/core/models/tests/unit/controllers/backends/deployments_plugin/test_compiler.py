# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import dataclasses
import shlex
import subprocess
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
import yaml
from nemo_deployments_plugin.entities import Container, SecretRef
from nemo_deployments_plugin.schema import CreateDeploymentConfigRequest
from nemo_helix_plugin.models.types import AuthContext, K8sNIMOperatorConfig, ToolCallConfig
from nhx.common.config import Runtime
from nhx.core.models.app import ModelWeightsType
from nhx.core.models.controllers.backends.common import DeploymentConfigView
from nhx.core.models.controllers.backends.deployments_plugin.compiler import (
    _busybox_image,
    compile_model_deployment,
)
from nhx.core.models.controllers.backends.deployments_plugin.config import DeploymentsPluginConfig
from nhx.core.models.controllers.backends.deployments_plugin.nim_compiler import (
    compile_nim_server_env,
    pod_security_context_for_engine,
)
from nhx.core.models.controllers.backends.deployments_plugin.request_converters import deployment_config_create_request
from nhx.core.models.controllers.backends.deployments_plugin.resolve import ResolvedPluginDeployment
from nhx.core.models.controllers.backends.vllm_compiler import MODEL_STORE_PATH


def _resolved(engine: str, *, lora: bool = False, runtime: Runtime = Runtime.KUBERNETES) -> ResolvedPluginDeployment:
    return ResolvedPluginDeployment(
        deployment=SimpleNamespace(name="my-dep", workspace="default", entity_version=1, auth_context=None),
        config=SimpleNamespace(engine=engine),
        model_entity=None,
        view=DeploymentConfigView(model_namespace="org", model_name="model", lora_enabled=lora),
        weights_type=ModelWeightsType.FILES_SERVICE,
        model_namespace="org",
        model_name="model",
        model_revision=None,
        files_hf_url="http://files/hf",
        huggingface_model_puller="puller:latest",
        runtime=runtime,
    )


_MODEL_SPECIFIC_NIM_1X = "nvcr.io/nim/meta/llama-3.1-8b-instruct"
# Retriever NIM 2.2.0 retired NIM_MODEL_NAME / NIM_MODEL_PATH and needs nimLegacy: false.
_RETRIEVER_NIM_2X = "nvcr.io/nim/nvidia/nemotron-3-embed-1b"
_MODEL_FREE_NIM = "nvcr.io/nim/nvidia/vllm-model-free-nim"
_SGLANG_MODEL_FREE_NIM = "nvcr.io/nim/nvidia/sglang-model-free-nim"


def test_vllm_weighted_chain_has_on_failure_puller_and_always_server() -> None:
    compiled = compile_model_deployment(_resolved("vllm"), DeploymentsPluginConfig())
    assert compiled.volume is not None
    assert compiled.puller_config is not None and compiled.puller_config.restart_policy == "OnFailure"
    assert compiled.server_config.restart_policy == "Always"
    assert compiled.puller_prerequisite is True
    assert compiled.server_config.containers[0].volume_mounts[0].read_only is True
    assert "nhx.nvidia.com/lora-adapters" not in compiled.server_config.labels


def test_docker_weights_volume_requests_init_chmod() -> None:
    # Docker named volumes are root-owned with no fs_group, so the weights volume
    # must be made writable (chmod) for the non-root puller. The compiler requests
    # this on the volume's docker backend config (docker analogue of k8s fsGroup).
    config = DeploymentsPluginConfig()
    compiled = compile_model_deployment(_resolved("vllm", runtime=Runtime.DOCKER), config)
    assert compiled.volume is not None
    docker_cfg = compiled.volume.backend_config.docker
    assert docker_cfg is not None
    assert docker_cfg.init_chmod == "0777"
    assert docker_cfg.init_image == _busybox_image(config)


def test_docker_weighted_server_fixes_pulled_weight_permissions() -> None:
    # The volume init chmod runs on an empty volume, so it cannot reach the 0600
    # HF tree manifest the puller writes later. A server init container fixes the
    # pulled contents before the non-root serving image checksums them.
    config = DeploymentsPluginConfig()
    compiled = compile_model_deployment(_resolved("nim", runtime=Runtime.DOCKER), config)
    init = compiled.server_config.init_containers[0]
    assert init.name == "weights-permissions-init"
    assert init.image == _busybox_image(config)
    assert init.command == ["sh", "-c", "chmod -R a+rX /model-store"]
    # The server mounts the weights read-only; the fixup needs write access.
    assert [(mount.name, mount.read_only) for mount in init.volume_mounts] == [(compiled.names.volume, False)]


@pytest.mark.parametrize("engine", ["nim", "vllm"])
def test_k8s_weighted_server_has_no_weights_permissions_init(engine: str) -> None:
    # A pod securityContext pins one uid for both the puller Job and the server, so
    # the manifest is already owned by the serving uid. Chmod-ing there would also
    # fail, since the mount root is owned by the fs_group rather than run_as_user.
    compiled = compile_model_deployment(_resolved(engine, runtime=Runtime.KUBERNETES), DeploymentsPluginConfig())
    assert "weights-permissions-init" not in [init.name for init in compiled.server_config.init_containers]


def test_k8s_generic_engine_fixes_pulled_weight_permissions() -> None:
    # The generic engine defaults to the image's own user, so no pod securityContext
    # is emitted and the root puller's 0600 manifest is unreadable by a non-root
    # serving image -- the same split docker has.
    config = DeploymentsPluginConfig()
    resolved = _resolved("generic", runtime=Runtime.KUBERNETES)
    resolved.view.image_name = "custom/server"
    assert pod_security_context_for_engine("generic", resolved.view, config) is None
    compiled = compile_model_deployment(resolved, config)
    assert compiled.server_config.init_containers[0].name == "weights-permissions-init"


def test_k8s_generic_engine_with_run_as_user_skips_permissions_init() -> None:
    # An explicit run_as_user restores the shared-uid guarantee.
    config = DeploymentsPluginConfig()
    resolved = _resolved("generic", runtime=Runtime.KUBERNETES)
    resolved.view.image_name = "custom/server"
    resolved.view.run_as_user = 1000
    compiled = compile_model_deployment(resolved, config)
    assert "weights-permissions-init" not in [init.name for init in compiled.server_config.init_containers]


def test_k8s_weights_volume_has_no_docker_init_chmod() -> None:
    # On k8s, pod securityContext/fs_group handles volume ownership, so no docker
    # init-chmod is emitted.
    compiled = compile_model_deployment(_resolved("vllm", runtime=Runtime.KUBERNETES), DeploymentsPluginConfig())
    assert compiled.volume is not None
    assert compiled.volume.backend_config.docker is None


def test_vllm_server_command_image_args_and_gpu() -> None:
    resolved = _resolved("vllm")
    resolved = ResolvedPluginDeployment(
        deployment=resolved.deployment,
        config=resolved.config,
        model_entity=resolved.model_entity,
        view=DeploymentConfigView(model_namespace="org", model_name="model", gpu=1),
        weights_type=resolved.weights_type,
        model_namespace=resolved.model_namespace,
        model_name=resolved.model_name,
        model_revision=resolved.model_revision,
        files_hf_url=resolved.files_hf_url,
        huggingface_model_puller=resolved.huggingface_model_puller,
        runtime=resolved.runtime,
    )
    compiled = compile_model_deployment(resolved, DeploymentsPluginConfig())
    server = compiled.server_config.containers[0]
    assert server.command == ["vllm", "serve"]
    assert server.args[0] == MODEL_STORE_PATH
    assert server.image == "docker.io/vllm/vllm-openai:v0.32.0"
    assert server.resources is not None
    assert server.resources.limits["nvidia.com/gpu"] == "1"
    assert compiled.puller_config is not None
    puller = compiled.puller_config.containers[0]
    puller_env = {item.name: item.value for item in puller.env}
    assert puller_env["HF_ENDPOINT"] == resolved.files_hf_url
    assert puller_env["HF_TOKEN"] == "service:models"
    # HF cache bookkeeping must land on the mounted PVC, not ephemeral container
    # storage, so large checkpoints don't overflow $HOME/.cache with ENOSPC.
    assert puller_env["HF_HOME"] == MODEL_STORE_PATH
    assert puller.command == ["python3", "-m", "nhx.core.models.tasks.weight_puller"]
    assert puller.args == ["--repo-id", "org/model", "--local-dir", "/model-store"]
    assert "nvidia.com/gpu" not in puller.resources.limits


def test_weight_puller_preserves_image_override_and_literal_revision() -> None:
    resolved = replace(
        _resolved("vllm"), huggingface_model_puller="example/helix-puller:custom", model_revision="refs/pr/7"
    )
    compiled = compile_model_deployment(resolved, DeploymentsPluginConfig())
    assert compiled.puller_config is not None
    puller = compiled.puller_config.containers[0]
    assert puller.image == "example/helix-puller:custom"
    assert puller.command == ["python3", "-m", "nhx.core.models.tasks.weight_puller"]
    assert puller.args[-2:] == ["--revision", "refs/pr/7"]


def test_nim_defaults_to_the_model_free_nim_image() -> None:
    compiled = compile_model_deployment(_resolved("nim"), DeploymentsPluginConfig())
    server = compiled.server_config.containers[0]
    assert server.image == "nvcr.io/nim/nvidia/vllm-model-free-nim:latest"


def test_nim_gpu_resources_without_override() -> None:
    resolved = _resolved("nim")
    resolved = ResolvedPluginDeployment(
        deployment=resolved.deployment,
        config=resolved.config,
        model_entity=resolved.model_entity,
        view=DeploymentConfigView(
            model_namespace="org",
            model_name="model",
            gpu=1,
            image_name="nvcr.io/nim/meta/llama-3.1-8b-instruct",
            image_tag="1.8.5",
        ),
        weights_type=ModelWeightsType.BAKED_CONTAINER,
        model_namespace=None,
        model_name=None,
        model_revision=None,
        files_hf_url=resolved.files_hf_url,
        huggingface_model_puller=resolved.huggingface_model_puller,
        runtime=Runtime.KUBERNETES,
    )
    compiled = compile_model_deployment(resolved, DeploymentsPluginConfig())
    server = compiled.server_config.containers[0]
    assert server.resources is not None
    assert server.resources.limits["nvidia.com/gpu"] == "1"


def test_nim_weighted_chain_sets_model_path_env() -> None:
    resolved = _resolved("nim")
    resolved.view.image_name = _MODEL_SPECIFIC_NIM_1X
    secret_ref = SecretRef(workspace="system", name="ngc-api-key")
    with patch(
        "nhx.core.models.controllers.backends.deployments_plugin.compiler.platform_ngc_secret_ref",
        return_value=secret_ref,
    ):
        compiled = compile_model_deployment(resolved, DeploymentsPluginConfig())
    assert compiled.volume is not None
    assert compiled.puller_config is not None
    env_items = compiled.server_config.containers[0].env
    env = {item.name: item.value for item in env_items}
    assert env["NIM_MODEL_NAME"] == "/model-store"
    assert env["NIM_MODEL_PATH"] == "/model-store"
    assert env["NIM_SERVED_MODEL_NAME"] == "org/model"
    assert env["NIM_FT_MODEL"] == "/model-store"
    assert env["NIM_CUSTOM_MODEL"] == "/model-store"
    ngc_env = next(item for item in env_items if item.name == "NGC_API_KEY")
    assert ngc_env.value is None
    assert ngc_env.secret_ref == secret_ref
    assert "resolved-secret" not in compiled.server_config.model_dump_json()


def test_nim_non_legacy_weighted_chain_uses_engine_model_env() -> None:
    # NIM images that retired NIM_MODEL_NAME / NIM_MODEL_PATH fail config
    # validation when either name is present, so the two cannot be emitted
    # alongside their replacements.
    resolved = _resolved("nim")
    resolved.view.image_name = _RETRIEVER_NIM_2X
    resolved.view.override_config = {"nimLegacy": False}
    with patch(
        "nhx.core.models.controllers.backends.deployments_plugin.compiler.platform_ngc_secret_ref",
        return_value=SecretRef(workspace="system", name="ngc-api-key"),
    ):
        compiled = compile_model_deployment(resolved, DeploymentsPluginConfig())
    env = {item.name: item.value for item in compiled.server_config.containers[0].env}
    assert env["NIM_ENGINE_MODEL_NAME"] == "org/model"
    assert env["NIM_ENGINE_MODEL_PATH"] == "/model-store"
    assert "NIM_MODEL_NAME" not in env
    assert "NIM_MODEL_PATH" not in env
    assert env["NIM_SERVED_MODEL_NAME"] == "org/model"


@pytest.mark.parametrize("runtime", [Runtime.KUBERNETES, Runtime.DOCKER])
@pytest.mark.parametrize(
    "path_env",
    [
        {"NIM_ENGINE_MODEL_PATH": "alternates/hf"},
        {"NIM_MODEL_PATH": "/alternates/hf"},
    ],
)
def test_nim_additional_envs_path_overrides_weights_dir_only(runtime: Runtime, path_env: dict[str, str]) -> None:
    resolved = _resolved("nim", runtime=runtime)
    resolved.view.image_name = _RETRIEVER_NIM_2X
    resolved.view.override_config = {"nimLegacy": False}
    resolved.view.additional_envs = path_env
    with patch(
        "nhx.core.models.controllers.backends.deployments_plugin.compiler.platform_ngc_secret_ref",
        return_value=SecretRef(workspace="system", name="ngc-api-key"),
    ):
        compiled = compile_model_deployment(resolved, DeploymentsPluginConfig())
    env = {item.name: item.value for item in compiled.server_config.containers[0].env}
    assert env["NIM_ENGINE_MODEL_NAME"] == "org/model"
    assert env["NIM_ENGINE_MODEL_PATH"] == "/model-store/alternates/hf"
    assert env["NIM_FT_MODEL"] == "/model-store/alternates/hf"
    assert env["NIM_CUSTOM_MODEL"] == "/model-store/alternates/hf"


@pytest.mark.parametrize("bad_path", ["../x", "foo/../bar", "/model-store/../etc"])
def test_nim_additional_envs_path_outside_mount_is_rejected(bad_path: str) -> None:
    resolved = _resolved("nim")
    resolved.view.additional_envs = {"NIM_ENGINE_MODEL_PATH": bad_path}
    with pytest.raises(ValueError, match="must stay under"):
        compile_model_deployment(resolved, DeploymentsPluginConfig())


def test_nim_baked_engine_model_name_falls_back_to_model_entity() -> None:
    resolved = _resolved("nim")
    resolved = ResolvedPluginDeployment(
        deployment=resolved.deployment,
        config=resolved.config,
        model_entity=SimpleNamespace(
            workspace="default",
            name="nemotron-3-embed-1b",
            spec=None,
            trust_remote_code=False,
        ),
        view=DeploymentConfigView(image_name=_RETRIEVER_NIM_2X, override_config={"nimLegacy": False}),
        weights_type=ModelWeightsType.BAKED_CONTAINER,
        model_namespace=None,
        model_name=None,
        model_revision=None,
        files_hf_url=resolved.files_hf_url,
        huggingface_model_puller=resolved.huggingface_model_puller,
        runtime=resolved.runtime,
    )
    with patch(
        "nhx.core.models.controllers.backends.deployments_plugin.compiler.platform_ngc_secret_ref",
        return_value=SecretRef(workspace="system", name="ngc-api-key"),
    ):
        compiled = compile_model_deployment(resolved, DeploymentsPluginConfig())
    env = {item.name: item.value for item in compiled.server_config.containers[0].env}
    assert env["NIM_ENGINE_MODEL_NAME"] == "default/nemotron-3-embed-1b"
    assert "NIM_SERVED_MODEL_NAME" not in env
    assert "NIM_ENGINE_MODEL_PATH" not in env
    assert "NIM_MODEL_NAME" not in env


def test_nim_explicit_ngc_env_is_not_persisted_as_plaintext() -> None:
    resolved = _resolved("nim")
    resolved.view.additional_envs = {"NGC_API_KEY": "explicit-value"}
    with patch(
        "nhx.core.models.controllers.backends.deployments_plugin.compiler.platform_ngc_secret_ref",
        return_value=SecretRef(workspace="system", name="ngc-api-key"),
    ):
        compiled = compile_model_deployment(resolved, DeploymentsPluginConfig())

    ngc_env = next(item for item in compiled.server_config.containers[0].env if item.name == "NGC_API_KEY")
    assert ngc_env.value is None
    assert ngc_env.secret_ref == SecretRef(workspace="system", name="ngc-api-key")
    assert "explicit-value" not in compiled.server_config.model_dump_json(by_alias=True)


def test_nim_explicit_ngc_env_fails_without_platform_secret_ref() -> None:
    resolved = _resolved("nim")
    resolved.view.additional_envs = {"NGC_API_KEY": "explicit-value"}
    with (
        patch(
            "nhx.core.models.controllers.backends.deployments_plugin.compiler.platform_ngc_secret_ref",
            return_value=None,
        ),
        pytest.raises(ValueError, match="platform.ngc_api_key_secret"),
    ):
        compile_model_deployment(resolved, DeploymentsPluginConfig())


def test_nim_multi_llm_weighted_omits_ft_model_env() -> None:
    resolved = _resolved("nim")
    resolved = ResolvedPluginDeployment(
        deployment=resolved.deployment,
        config=resolved.config,
        model_entity=resolved.model_entity,
        view=DeploymentConfigView(
            model_namespace="nvidia",
            model_name="Llama-3.1-Nemotron-Nano-4B-v1.1",
            image_name="nvcr.io/nim/nvidia/llm-nim",
        ),
        weights_type=resolved.weights_type,
        model_namespace="nvidia",
        model_name="Llama-3.1-Nemotron-Nano-4B-v1.1",
        model_revision=resolved.model_revision,
        files_hf_url=resolved.files_hf_url,
        huggingface_model_puller=resolved.huggingface_model_puller,
        runtime=resolved.runtime,
    )
    compiled = compile_model_deployment(resolved, DeploymentsPluginConfig())
    env = {item.name: item.value for item in compiled.server_config.containers[0].env}
    assert env["NIM_MODEL_NAME"] == "/model-store"
    assert "NIM_FT_MODEL" not in env
    assert "NIM_CUSTOM_MODEL" not in env
    assert env["NIM_SERVED_MODEL_NAME"] == "nvidia/Llama-3.1-Nemotron-Nano-4B-v1.1"


@pytest.mark.parametrize("engine", ["nim", "vllm"])
def test_tool_call_plugin_mount_reaches_engine_config(engine: str) -> None:
    resolved = _resolved(engine)
    resolved = ResolvedPluginDeployment(
        deployment=resolved.deployment,
        config=resolved.config,
        model_entity=resolved.model_entity,
        view=DeploymentConfigView(
            model_namespace="org",
            model_name="model",
            image_name="nvcr.io/nim/nvidia/llm-nim",
            tool_call_config=ToolCallConfig(
                tool_call_plugin="test-ws/my-plugin-fileset",
                tool_call_parser="custom",
                auto_tool_choice=True,
            ),
        ),
        weights_type=resolved.weights_type,
        model_namespace=resolved.model_namespace,
        model_name=resolved.model_name,
        model_revision=resolved.model_revision,
        files_hf_url=resolved.files_hf_url,
        huggingface_model_puller="nvcr.io/nvidia/model-puller:latest",
        runtime=resolved.runtime,
    )
    compiled = compile_model_deployment(resolved, DeploymentsPluginConfig())
    assert len(compiled.server_config.init_containers) == 3
    pull = compiled.server_config.init_containers[1]
    assert pull.command == ["download", "test-ws/my-plugin-fileset", "--local-dir", "/scratch/plugin"]
    pull_env = {item.name: item.value for item in pull.env}
    assert pull_env["HF_TOKEN"] == "service:models"
    assert pull_env["HF_ENDPOINT"] == resolved.files_hf_url
    server = compiled.server_config.containers[0]
    if engine == "nim":
        server_env = {item.name: item.value for item in server.env}
        assert server_env["NIM_TOOL_PARSER_PLUGIN"] == "/model-store/plugin/plugin.py"
    else:
        assert server.args[server.args.index("--tool-parser-plugin") + 1] == "/model-store/plugin/plugin.py"
        assert server.args[server.args.index("--tool-call-parser") + 1] == "custom"
        assert "--enable-auto-tool-choice" in server.args
        assert "test-ws/my-plugin-fileset" not in server.args


def _model_free_resolved() -> ResolvedPluginDeployment:
    resolved = _resolved("nim")
    resolved.view.image_name = _MODEL_FREE_NIM
    return resolved


def _env_dict(container: Container) -> dict[str, str]:
    return {item.name: item.value for item in container.env if item.value is not None}


# An unset image uses the platform default, the model-free NIM.
@pytest.mark.parametrize(
    "image_name",
    [
        None,
        "nvcr.io/nim/nvidia/vllm-model-free-nim",
        "nvcr.io/nim/nvidia/model-free-nim",
        "mirror.example.com/model-free-nim",
        _SGLANG_MODEL_FREE_NIM,
    ],
)
@pytest.mark.parametrize("override_config", [None, {"nimLegacy": False}])
def test_nim_model_free_weighted_chain_sets_only_the_env_it_reads(
    image_name: str | None, override_config: dict | None
) -> None:
    # The model-free NIM reads NIM_MODEL_PATH whatever nimLegacy says; NIM_ENGINE_* and the
    # model-specific override pair (NIM_FT_MODEL / NIM_CUSTOM_MODEL) would be ignored.
    resolved = _resolved("nim")
    resolved.view.image_name = image_name
    resolved.view.override_config = override_config
    compiled = compile_model_deployment(resolved, DeploymentsPluginConfig())
    env = _env_dict(compiled.server_config.containers[0])
    assert env["NIM_MODEL_PATH"] == "/model-store"
    assert env["NIM_SERVED_MODEL_NAME"] == "org/model"
    for unread in (
        "NIM_MODEL_NAME",
        "NIM_FT_MODEL",
        "NIM_CUSTOM_MODEL",
        "NIM_ENGINE_MODEL_PATH",
        "NIM_ENGINE_MODEL_NAME",
        "NIM_PASSTHROUGH_ARGS",
    ):
        assert unread not in env


def test_nim_model_free_trust_remote_code_sets_only_trust_custom_code() -> None:
    resolved = replace(
        _model_free_resolved(),
        model_entity=SimpleNamespace(workspace="default", name="model", spec=None, trust_remote_code=True),
    )
    compiled = compile_model_deployment(resolved, DeploymentsPluginConfig())
    env = _env_dict(compiled.server_config.containers[0])
    assert env["NIM_TRUST_CUSTOM_CODE"] == "1"
    assert "NIM_FORCE_TRUST_REMOTE_CODE" not in env


def test_nim_model_free_passes_tool_calling_as_passthrough_args() -> None:
    resolved = replace(_model_free_resolved(), huggingface_model_puller="nvcr.io/nvidia/model-puller:latest")
    resolved.view.tool_call_config = ToolCallConfig(
        tool_call_plugin="test-ws/my-plugin-fileset", tool_call_parser="my_parser", auto_tool_choice=True
    )
    compiled = compile_model_deployment(resolved, DeploymentsPluginConfig())
    env = _env_dict(compiled.server_config.containers[0])
    assert shlex.split(env["NIM_PASSTHROUGH_ARGS"]) == [
        "--tool-call-parser",
        "my_parser",
        "--tool-parser-plugin",
        "/model-store/plugin/plugin.py",
        "--enable-auto-tool-choice",
    ]
    for unread in ("NIM_TOOL_CALL_PARSER", "NIM_TOOL_PARSER_PLUGIN", "NIM_ENABLE_AUTO_TOOL_CHOICE"):
        assert unread not in env


def test_nim_model_free_deployment_tool_calling_overrides_the_model_entity() -> None:
    resolved = replace(
        _model_free_resolved(),
        model_entity=SimpleNamespace(
            workspace="default",
            name="model",
            spec=SimpleNamespace(
                chat_template=None,
                tool_call_config=ToolCallConfig(
                    tool_call_plugin=None, tool_call_parser="llama3_json", auto_tool_choice=True
                ),
            ),
            trust_remote_code=False,
        ),
    )
    resolved.view.tool_call_config = ToolCallConfig(
        tool_call_plugin=None, tool_call_parser="hermes", auto_tool_choice=False
    )
    compiled = compile_model_deployment(resolved, DeploymentsPluginConfig())
    env = _env_dict(compiled.server_config.containers[0])
    assert shlex.split(env["NIM_PASSTHROUGH_ARGS"]) == ["--tool-call-parser", "hermes"]


def test_nim_model_free_user_passthrough_args_come_last_so_they_win() -> None:
    resolved = _model_free_resolved()
    resolved.view.tool_call_config = ToolCallConfig(
        tool_call_plugin=None, tool_call_parser="hermes", auto_tool_choice=None
    )
    resolved.view.additional_envs = {"NIM_PASSTHROUGH_ARGS": "--tool-call-parser llama3_json --max-num-seqs 16"}
    compiled = compile_model_deployment(resolved, DeploymentsPluginConfig())
    env = _env_dict(compiled.server_config.containers[0])
    assert env["NIM_PASSTHROUGH_ARGS"] == "--tool-call-parser hermes --tool-call-parser llama3_json --max-num-seqs 16"


def test_nim_sglang_model_free_omits_flags_sglang_rejects() -> None:
    resolved = _resolved("nim")
    resolved.view.image_name = _SGLANG_MODEL_FREE_NIM
    resolved.view.tool_call_config = ToolCallConfig(
        tool_call_plugin=None, tool_call_parser="qwen25", auto_tool_choice=True
    )
    compiled = compile_model_deployment(resolved, DeploymentsPluginConfig())
    env = _env_dict(compiled.server_config.containers[0])
    assert shlex.split(env["NIM_PASSTHROUGH_ARGS"]) == ["--tool-call-parser", "qwen25"]
    assert env["NIM_MODEL_PATH"] == "/model-store"


@pytest.mark.parametrize("image_name", [None, _SGLANG_MODEL_FREE_NIM])
@pytest.mark.parametrize("runtime", [Runtime.KUBERNETES, Runtime.DOCKER])
def test_nim_readiness_probe_outlasts_the_sglang_health_check(image_name: str | None, runtime: Runtime) -> None:
    # SGLang's health check takes just over a second, which a 1s probe timeout never sees succeed.
    resolved = _resolved("nim", lora=True, runtime=runtime)
    resolved.view.image_name = image_name
    compiled = compile_model_deployment(resolved, DeploymentsPluginConfig())
    probe = compiled.server_config.containers[0].readiness_probe
    assert probe is not None
    assert probe.timeout_seconds == 5


def test_nim_sglang_model_free_rejects_a_tool_parser_plugin() -> None:
    resolved = replace(_resolved("nim"), huggingface_model_puller="nvcr.io/nvidia/model-puller:latest")
    resolved.view.image_name = _SGLANG_MODEL_FREE_NIM
    resolved.view.tool_call_config = ToolCallConfig(
        tool_call_plugin="test-ws/my-plugin-fileset", tool_call_parser="qwen25", auto_tool_choice=None
    )
    with pytest.raises(ValueError, match="SGLang"):
        compile_model_deployment(resolved, DeploymentsPluginConfig())


def test_nim_model_free_writes_the_chat_template_to_a_file(tmp_path: Path) -> None:
    # The model-free NIM treats any --chat-template value containing "." or "/" as a file path,
    # so an inline template would fail startup; the template is written to scratch instead.
    chat_template = "{%- for m in messages %}{{ m['content'] | trim }}\n{%- endfor %}$HOME \"quoted\""
    resolved = _model_free_resolved()
    resolved.view.chat_template = chat_template
    compiled = compile_model_deployment(resolved, DeploymentsPluginConfig())
    server = compiled.server_config.containers[0]
    env = _env_dict(server)
    assert shlex.split(env["NIM_PASSTHROUGH_ARGS"]) == ["--chat-template", "/scratch/chat_template.jinja"]
    assert "NIM_CHAT_TEMPLATE" not in env
    assert compiled.scratch_volume is not None
    assert any(mount.mount_path == "/scratch" for mount in server.volume_mounts)

    writer = next(c for c in compiled.server_config.init_containers if c.name == "chat-template-write")
    assert writer.volume_mounts[0].mount_path == "/scratch"
    script = writer.command[2].replace("/scratch", str(tmp_path))
    subprocess.run([*writer.command[:2], script], env=_env_dict(writer), check=True)
    assert (tmp_path / "chat_template.jinja").read_text() == chat_template


def test_nim_model_free_chat_template_requires_a_path() -> None:
    resolved = _model_free_resolved()
    resolved.view.chat_template = "{{ messages }}"
    with pytest.raises(ValueError, match="chat_template_path"):
        compile_nim_server_env(resolved, DeploymentsPluginConfig(), weighted=True, tool_call_plugin_path=None)


def test_nim_1x_keeps_tool_calling_and_chat_template_env() -> None:
    resolved = _resolved("nim")
    resolved.view.image_name = "nvcr.io/nim/nvidia/llm-nim"
    resolved.view.chat_template = "{{ messages }}"
    resolved.view.tool_call_config = ToolCallConfig(
        tool_call_plugin=None, tool_call_parser="hermes", auto_tool_choice=False
    )
    compiled = compile_model_deployment(resolved, DeploymentsPluginConfig())
    env = _env_dict(compiled.server_config.containers[0])
    assert env["NIM_CHAT_TEMPLATE"] == "{{ messages }}"
    assert env["NIM_TOOL_CALL_PARSER"] == "hermes"
    assert env["NIM_ENABLE_AUTO_TOOL_CHOICE"] == "0"
    assert "NIM_PASSTHROUGH_ARGS" not in env
    assert not any(c.name == "chat-template-write" for c in compiled.server_config.init_containers)


def test_nim_k8s_nim_operator_config_maps_tolerations_and_resources() -> None:
    resolved = _resolved("nim")
    resolved = ResolvedPluginDeployment(
        deployment=resolved.deployment,
        config=resolved.config,
        model_entity=resolved.model_entity,
        view=DeploymentConfigView(
            model_namespace="org",
            model_name="model",
            k8s_nim_operator_config=K8sNIMOperatorConfig(
                tolerations=[{"key": "nvidia.com/gpu", "operator": "Exists", "effect": "NoSchedule"}],
                node_selector={"node-type": "gpu-node"},
                resources={"requests": {"cpu": "4"}, "limits": {"memory": "32Gi"}},
                startup_probe_grace_seconds=600,
            ),
        ),
        weights_type=resolved.weights_type,
        model_namespace=resolved.model_namespace,
        model_name=resolved.model_name,
        model_revision=resolved.model_revision,
        files_hf_url=resolved.files_hf_url,
        huggingface_model_puller=resolved.huggingface_model_puller,
        runtime=Runtime.KUBERNETES,
    )
    compiled = compile_model_deployment(resolved, DeploymentsPluginConfig())
    k8s = compiled.server_config.backend_config.k8s
    assert k8s is not None
    assert len(k8s.tolerations) == 1
    assert k8s.tolerations[0].key == "nvidia.com/gpu"
    assert k8s.affinity is not None
    server = compiled.server_config.containers[0]
    assert server.resources.requests["cpu"] == "4"
    assert server.resources.limits["memory"] == "32Gi"
    assert server.readiness_probe is not None
    assert server.readiness_probe.failure_threshold == 60
    assert k8s.security_context is not None
    assert k8s.security_context.run_as_user == 1000
    assert k8s.security_context.run_as_group == 2000


def test_nim_override_config_wins_over_k8s_nim_operator_config() -> None:
    resolved = _resolved("nim")
    resolved = ResolvedPluginDeployment(
        deployment=resolved.deployment,
        config=resolved.config,
        model_entity=resolved.model_entity,
        view=DeploymentConfigView(
            model_namespace="org",
            model_name="model",
            k8s_nim_operator_config=K8sNIMOperatorConfig(
                node_selector={"zone": "a"},
                resources={"requests": {"cpu": "2"}},
            ),
            override_config={
                "nodeSelector": {"zone": "override-zone"},
                "resources": {"requests": {"cpu": "16"}, "limits": {"nvidia.com/gpu": "2"}},
            },
        ),
        weights_type=ModelWeightsType.BAKED_CONTAINER,
        model_namespace=None,
        model_name=None,
        model_revision=None,
        files_hf_url=resolved.files_hf_url,
        huggingface_model_puller=resolved.huggingface_model_puller,
        runtime=Runtime.KUBERNETES,
    )
    compiled = compile_model_deployment(resolved, DeploymentsPluginConfig())
    server = compiled.server_config.containers[0]
    assert server.resources.requests["cpu"] == "16"
    # Shared memory follows the GPUs the override requests, not the deployment's gpu count (0).
    assert compiled.server_config.shm_size == "16Gi"
    k8s = compiled.server_config.backend_config.k8s
    assert k8s is not None
    assert k8s.affinity is not None


def test_generic_weightless_is_server_only() -> None:
    resolved = _resolved("generic")
    resolved = ResolvedPluginDeployment(
        deployment=resolved.deployment,
        config=resolved.config,
        model_entity=None,
        view=DeploymentConfigView(
            image_name="custom/image",
            image_tag="1",
            additional_args=["python3", "-m", "http.server", "8000"],
        ),
        weights_type=ModelWeightsType.BAKED_CONTAINER,
        model_namespace=None,
        model_name=None,
        model_revision=None,
        files_hf_url=resolved.files_hf_url,
        huggingface_model_puller=resolved.huggingface_model_puller,
        runtime=resolved.runtime,
    )
    compiled = compile_model_deployment(resolved, DeploymentsPluginConfig())
    assert compiled.volume is None
    assert compiled.puller_config is None
    assert compiled.puller_prerequisite is False
    assert compiled.server_config.containers[0].image == "custom/image:1"
    assert compiled.server_config.containers[0].args == ["python3", "-m", "http.server", "8000"]
    assert compiled.server_config.containers[0].command == []
    k8s = compiled.server_config.backend_config.k8s
    assert k8s is None


def test_lora_uses_native_sidecar_on_k8s_and_container_on_docker() -> None:
    config = DeploymentsPluginConfig()
    platform = MagicMock()
    platform.base_url = "http://platform.example:8080"
    with (
        patch(
            "nhx.core.models.controllers.backends.deployments_plugin.compiler.get_qualified_image",
            return_value="registry/nhx-api:tag",
        ),
        patch(
            "nhx.core.models.controllers.backends.deployments_plugin.compiler.get_platform_config",
            return_value=platform,
        ),
    ):
        k8s = compile_model_deployment(_resolved("vllm", lora=True), config)
        docker = compile_model_deployment(_resolved("vllm", lora=True, runtime=Runtime.DOCKER), config)

    assert k8s.scratch_volume is not None
    assert k8s.server_config.labels["nhx.nvidia.com/lora-adapters"] == "true"
    assert docker.server_config.labels["nhx.nvidia.com/lora-adapters"] == "true"
    # The server accepts adapters up to the configured rank, not vLLM's default of 16.
    server_args = k8s.server_config.containers[0].args
    assert server_args[server_args.index("--max-lora-rank") + 1] == str(config.default_vllm_max_lora_rank) == "32"
    init = k8s.server_config.init_containers[0]
    assert init.name == "lora-cache-init"
    assert init.image == "docker.io/library/busybox:latest"
    # The sidecar stages downloads in .lora-staging next to the serving directory, so that is made writable too, as is the sidecar's XDG dir (a reused volume may hold a root-owned one).
    assert init.command == [
        "sh",
        "-c",
        "mkdir -p /scratch/loras /scratch/.lora-staging /scratch/.local && "
        "chmod -R 777 /scratch/loras /scratch/.lora-staging /scratch/.local",
    ]
    sidecar = k8s.server_config.init_containers[-1]
    assert sidecar.restart_policy == "Always"
    assert sidecar.image == "registry/nhx-api:tag"
    assert sidecar.command == ["python", "-m", "nhx.core.models.sidecars.adapters.main"]
    env = {item.name: item.value for item in sidecar.env}
    assert env["NIM_PEFT_SOURCE"] == "/scratch/loras"
    # Sidecar writes under $XDG_STATE_HOME, $XDG_DATA_HOME (via nhx_user_data_dir), and
    # $XDG_CONFIG_HOME. All three must land on the writable scratch volume, not the image
    # $HOME (unwritable under the pod's vLLM uid). Invoking the adapters module directly
    # (not `nemo services run`) avoids the platform runner's home-dir writes that caused
    # PermissionError / READY→PENDING regressions (NVBug 6573168). See _lora_sidecar.
    assert env["XDG_STATE_HOME"] == "/scratch/.local"
    assert env["XDG_DATA_HOME"] == "/scratch/.local"
    assert env["XDG_CONFIG_HOME"] == "/scratch/.local"
    assert env["VLLM_LORA_BASE_MODEL_OVERRIDE"] == "/model-store"
    assert env["NHX_BASE_URL"] == "http://platform.example:8080"
    assert env["VLLM_ENDPOINT"] == "http://127.0.0.1:8000"
    assert len(docker.server_config.containers) == 2
    # The docker sidecar's command becomes docker's entrypoint (replacing the
    # image ENTRYPOINT), so it must be a complete executable list, never a bare
    # `-m` fragment (which runc would look up as the executable -> `exec: "-m"`).
    docker_sidecar = docker.server_config.containers[1]
    assert docker_sidecar.name == "lora-adapters"
    assert docker_sidecar.command == ["python", "-m", "nhx.core.models.sidecars.adapters.main"]
    assert docker_sidecar.command[0] != "-m"


def test_docker_lora_sidecar_command_is_a_valid_executable_under_override() -> None:
    """A LoRA sidecar command overridden in config must still be a valid executable.

    The docker backend maps ``Container.command`` onto docker's ``entrypoint``,
    replacing the image ENTRYPOINT, so a bare ``["-m", "<module>"]`` fragment
    makes runc treat ``-m`` as the executable and fail with ``exec: "-m":
    executable file not found in $PATH``. This guards the config override shape
    (mirroring the local.yaml deployments-plugin section) so that regression is
    caught in unit tests rather than only on a live docker deployment.
    """
    config = DeploymentsPluginConfig(
        lora_sidecar_image_name="nhx-customizer-tasks",
        lora_sidecar_command=["python", "-m", "nhx.core.models.sidecars.adapters.main"],
    )
    platform = MagicMock()
    platform.base_url = "http://platform.example:8080"
    with (
        patch(
            "nhx.core.models.controllers.backends.deployments_plugin.compiler.get_qualified_image",
            return_value="registry/nhx-customizer-tasks:tag",
        ),
        patch(
            "nhx.core.models.controllers.backends.deployments_plugin.compiler.get_platform_config",
            return_value=platform,
        ),
    ):
        docker = compile_model_deployment(_resolved("vllm", lora=True, runtime=Runtime.DOCKER), config)

    sidecar = docker.server_config.containers[1]
    assert sidecar.name == "lora-adapters"
    # command[0] is what the docker backend uses as the entrypoint executable; it
    # must be a real program, not an interpreter flag.
    assert sidecar.command
    assert sidecar.command[0] != "-m"
    assert sidecar.command == ["python", "-m", "nhx.core.models.sidecars.adapters.main"]


def _repo_root() -> Path:
    """Walk up from this test file to the repo root (the dir holding ``packages/``)."""
    for parent in Path(__file__).resolve().parents:
        if (parent / "packages" / "nhx_platform" / "config" / "local.yaml").is_file():
            return parent
    raise AssertionError("could not locate repo root from test file")


@pytest.mark.parametrize(
    "config_rel_path",
    [
        "packages/nhx_platform/config/local.yaml",
        "packages/nhx_platform_runner/src/nhx/platform_runner/config/local.yaml",
    ],
)
def test_shipped_local_yaml_lora_sidecar_command_is_a_valid_executable(config_rel_path: str) -> None:
    """The shipped local.yaml overrides must not reintroduce the bare ``-m`` bug.

    The docker backend maps ``lora_sidecar_command`` onto docker's ``entrypoint``
    (replacing the image ENTRYPOINT), so ``command[0]`` is the executable. A bare
    ``["-m", "<module>"]`` fragment makes runc fail with ``exec: "-m"``. This test
    reads the ACTUAL shipped config files (not a hardcoded config object), so a
    future revert of either ``local.yaml`` back to a relative ``-m`` fragment fails
    here rather than only on a live docker deployment.
    """
    doc = yaml.safe_load((_repo_root() / config_rel_path).read_text())
    plugin = doc["models"]["controller"]["backends"]["deployments_plugin"]
    command = plugin["lora_sidecar_command"]
    assert command, f"{config_rel_path}: lora_sidecar_command must not be empty"
    assert command[0] != "-m", (
        f"{config_rel_path}: lora_sidecar_command[0] is '-m'; the docker backend maps command -> "
        "entrypoint, so command[0] must be a real executable (e.g. 'python'), not an interpreter flag"
    )
    assert not command[0].startswith("-"), (
        f"{config_rel_path}: lora_sidecar_command[0] '{command[0]}' looks like a flag, not an executable"
    )


def test_lora_scratch_volume_is_writable_for_the_docker_sidecar_only_on_docker() -> None:
    # The sidecar runs as the non-root nhx-api image user and writes its XDG dir at the scratch volume
    # root. A new docker volume is root-owned 0755 with no fs_group, so docker needs the init chmod
    # (as for the weights volume); on k8s the pod securityContext handles ownership.
    config = DeploymentsPluginConfig()
    platform = MagicMock()
    platform.base_url = "http://platform.example:8080"
    with (
        patch(
            "nhx.core.models.controllers.backends.deployments_plugin.compiler.get_qualified_image",
            return_value="registry/nhx-api:tag",
        ),
        patch(
            "nhx.core.models.controllers.backends.deployments_plugin.compiler.get_platform_config",
            return_value=platform,
        ),
    ):
        docker = compile_model_deployment(_resolved("vllm", lora=True, runtime=Runtime.DOCKER), config)
        k8s = compile_model_deployment(_resolved("vllm", lora=True), config)

    assert docker.scratch_volume is not None
    docker_cfg = docker.scratch_volume.backend_config.docker
    assert docker_cfg is not None
    assert docker_cfg.init_chmod == "0777"
    assert docker_cfg.init_image == _busybox_image(config)
    assert k8s.scratch_volume is not None
    assert k8s.scratch_volume.backend_config.docker is None


def test_non_lora_docker_scratch_volume_gets_no_init_chmod() -> None:
    # Only the LoRA sidecar needs the 0777 scratch root; a chat-template scratch volume must not
    # depend on an extra init container.
    resolved = _model_free_resolved()
    resolved.view.chat_template = "{{ messages }}"
    resolved = dataclasses.replace(resolved, runtime=Runtime.DOCKER)
    compiled = compile_model_deployment(resolved, DeploymentsPluginConfig())

    assert compiled.scratch_volume is not None
    assert compiled.scratch_volume.backend_config.docker is None


def test_lora_sidecar_rewrites_loopback_nhx_base_url_for_docker() -> None:
    """Docker LoRA sidecars must not keep host loopback as NHX_BASE_URL (jobs/auth-proxy pattern)."""
    config = DeploymentsPluginConfig()
    platform = MagicMock()
    platform.base_url = "http://127.0.0.1:8080"
    platform.loopback_address = None
    with (
        patch(
            "nhx.core.models.controllers.backends.deployments_plugin.compiler.get_qualified_image",
            return_value="registry/nhx-api:tag",
        ),
        patch(
            "nhx.core.models.controllers.backends.deployments_plugin.compiler.get_platform_config",
            return_value=platform,
        ),
        patch(
            "nhx.core.models.controllers.backends.deployments_plugin.resolve.determine_loopback_override",
            return_value=None,
        ),
    ):
        k8s = compile_model_deployment(_resolved("vllm", lora=True), config)
        docker = compile_model_deployment(_resolved("vllm", lora=True, runtime=Runtime.DOCKER), config)

    k8s_env = {item.name: item.value for item in k8s.server_config.init_containers[-1].env}
    docker_env = {item.name: item.value for item in docker.server_config.containers[1].env}
    assert k8s_env["NHX_BASE_URL"] == "http://127.0.0.1:8080"
    assert docker_env["NHX_BASE_URL"] == "http://host.docker.internal:8080"

    platform.loopback_address = "172.16.83.1"
    with (
        patch(
            "nhx.core.models.controllers.backends.deployments_plugin.compiler.get_qualified_image",
            return_value="registry/nhx-api:tag",
        ),
        patch(
            "nhx.core.models.controllers.backends.deployments_plugin.compiler.get_platform_config",
            return_value=platform,
        ),
    ):
        docker_bridge = compile_model_deployment(_resolved("vllm", lora=True, runtime=Runtime.DOCKER), config)
    bridge_env = {item.name: item.value for item in docker_bridge.server_config.containers[1].env}
    assert bridge_env["NHX_BASE_URL"] == "http://172.16.83.1:8080"


def test_compile_model_deployment_adds_workload_identity_when_auth_context_present() -> None:
    resolved = _resolved("vllm")
    resolved.deployment.auth_context = AuthContext(principal_id="user:alice", principal_groups=["research"])
    resolved.deployment.entity_version = 3

    with (
        patch(
            "nhx.core.models.controllers.backends.deployments_plugin.compiler.is_workload_identity_token_exchange_enabled",
            return_value=True,
        ),
        patch(
            "nhx.core.models.controllers.backends.deployments_plugin.compiler.get_workload_identity_token_audience",
            return_value="model-audience",
        ),
    ):
        compiled = compile_model_deployment(resolved, DeploymentsPluginConfig())

    assert compiled.puller_config is not None
    assert compiled.puller_config.workload_identity is not None
    assert compiled.server_config.workload_identity is not None
    assert compiled.puller_config.workload_identity.workload_kind == "model_deployment"
    assert compiled.puller_config.workload_identity.workload_id == "my-dep/v3"
    assert compiled.puller_config.workload_identity.token_audience == "model-audience"
    assert compiled.server_config.workload_identity.workload_id == "my-dep/v3"
    assert compiled.server_config.workload_identity.token_audience == "model-audience"


def test_server_workload_identity_can_be_left_to_the_puller() -> None:
    resolved = _resolved("vllm")
    resolved.deployment.auth_context = AuthContext(principal_id="user:alice", principal_groups=["research"])
    with patch(
        "nhx.core.models.controllers.backends.deployments_plugin.compiler.is_workload_identity_token_exchange_enabled",
        return_value=True,
    ):
        compiled = compile_model_deployment(resolved, DeploymentsPluginConfig(server_workload_identity=False))

    assert compiled.server_config.workload_identity is None
    assert compiled.puller_config is not None and compiled.puller_config.workload_identity is not None


@pytest.mark.parametrize("engine", ["vllm", "nim", "generic"])
@pytest.mark.parametrize("runtime", [Runtime.KUBERNETES, Runtime.DOCKER])
@pytest.mark.parametrize("exchange", [False, True])
def test_authenticated_weight_puller_uses_creator_scoped_proxy(
    monkeypatch: pytest.MonkeyPatch, engine: str, runtime: Runtime, exchange: bool
) -> None:
    resolved = _resolved(engine, runtime=runtime)
    if engine == "generic":
        resolved.view.image_name = "custom/server"
    resolved.deployment.auth_context = AuthContext(principal_id="service:models", principal_on_behalf_of="user:alice")
    resolved = replace(resolved, files_hf_url="https://platform.test/apis/files/v2/hf")
    monkeypatch.setattr("nemo_deployments_plugin.deployment_auth.platform_auth_enabled", lambda: True)
    monkeypatch.setattr(
        "nemo_deployments_plugin.deployment_auth.is_workload_identity_token_exchange_enabled", lambda: exchange
    )
    monkeypatch.setattr("nemo_deployments_plugin.deployment_auth.auth_proxy_port", lambda: 8090)
    monkeypatch.setattr(
        "nhx.core.models.controllers.backends.deployments_plugin.compiler.is_workload_identity_token_exchange_enabled",
        lambda: exchange,
    )

    compiled = compile_model_deployment(resolved, DeploymentsPluginConfig())

    puller = compiled.puller_config
    assert puller is not None
    env = {item.name: item.value for item in puller.containers[0].env}
    assert env["HF_ENDPOINT"] == "http://127.0.0.1:8090/apis/files/v2/hf"
    if runtime == Runtime.DOCKER:
        assert puller.containers[0].args[-2:] == ["--proxy-health-url", "http://127.0.0.1:8090/healthz"]
    else:
        assert "--proxy-health-url" not in puller.containers[0].args
    assert "HF_TOKEN" not in env
    assert puller.auth_proxy_sidecar is True
    assert puller.auth_proxy_sidecar_identity == "models"
    assert puller.auth_proxy_sidecar_on_behalf_of == (None if exchange else "user:alice")
    assert (puller.workload_identity is not None) is exchange
    request = deployment_config_create_request(puller)
    payload = request.model_dump(by_alias=True, exclude_none=True)
    assert "authProxySidecar" not in payload
    # The public API chooses the service identity. Delegation comes from the
    # creator context captured when the controller creates the Deployment.
    assert "authProxySidecarIdentity" not in payload
    assert "authProxySidecarOnBehalfOf" not in payload
    server_request = CreateDeploymentConfigRequest.model_validate(payload)
    assert (server_request.workload_identity is not None) is exchange


@pytest.mark.parametrize("exchange", [False, True])
def test_weight_puller_refuses_missing_creator(monkeypatch: pytest.MonkeyPatch, exchange: bool) -> None:
    monkeypatch.setattr("nemo_deployments_plugin.deployment_auth.platform_auth_enabled", lambda: True)
    monkeypatch.setattr(
        "nemo_deployments_plugin.deployment_auth.is_workload_identity_token_exchange_enabled", lambda: exchange
    )
    with pytest.raises(ValueError, match="requires creator auth context"):
        compile_model_deployment(_resolved("vllm"), DeploymentsPluginConfig())


def test_vllm_multi_gpu_without_model_spec_is_not_compiled() -> None:
    # Model registered a moment ago, spec not populated: do not start an engine on TP=1 across 2 GPUs.
    resolved = _resolved("vllm")
    resolved.view.gpu = 2
    with pytest.raises(ValueError, match="--tensor-parallel-size"):
        compile_model_deployment(resolved, DeploymentsPluginConfig())


@pytest.mark.parametrize("engine", ["vllm", "nim"])
@pytest.mark.parametrize(("gpu", "expected"), [(4, "32Gi"), (1, "8Gi"), (0, None)])
def test_gpu_server_gets_shared_memory_per_gpu(engine: str, gpu: int, expected: str | None) -> None:
    # Multi-GPU servers fail at startup on the 64Mi runtime default for /dev/shm.
    resolved = _resolved(engine)
    resolved.view.gpu = gpu
    # No model spec, so vLLM needs an explicit tensor parallel size on more than one GPU.
    resolved.view.additional_args = ["--tensor-parallel-size", str(gpu)] if gpu > 1 else None
    compiled = compile_model_deployment(resolved, DeploymentsPluginConfig())
    assert compiled.server_config.shm_size == expected
    # The controller sends the plugin a request DTO, which must carry the field. Unset takes the
    # plugin's 8Gi default.
    assert deployment_config_create_request(compiled.server_config).shm_size == (expected or "8Gi")
    assert compiled.puller_config is not None and compiled.puller_config.shm_size is None


@pytest.mark.parametrize("engine", ["vllm", "nim"])
def test_server_fs_group_can_be_left_to_the_puller(engine: str) -> None:
    """An executor that rejects fsGroup (runai) gets a server without one; the puller keeps it."""
    default = compile_model_deployment(_resolved(engine), DeploymentsPluginConfig())
    assert default.server_config.backend_config.k8s.security_context.fs_group is not None

    compiled = compile_model_deployment(_resolved(engine), DeploymentsPluginConfig(server_fs_group=False))
    server = compiled.server_config.backend_config.k8s.security_context
    puller = compiled.puller_config.backend_config.k8s.security_context
    assert server.fs_group is None
    assert (server.run_as_user, server.run_as_group) == (puller.run_as_user, puller.run_as_group)  # still not root
    assert server.run_as_user not in (None, 0)
    assert puller.fs_group == puller.run_as_group  # the puller still makes the volume group-writable
