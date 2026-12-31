# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import math
import re
from abc import ABC
from datetime import datetime
from decimal import ROUND_CEILING, ROUND_FLOOR, Decimal
from enum import Enum, StrEnum
from typing import Annotated, Any, Dict, List, Literal, Optional, Self, Union
from urllib.parse import urlparse

from nemo_helix_plugin.inference_middleware import BackendFormat
from nemo_helix_plugin.models.backends import (
    GenericHTTPBackendConfig,
    ModelProviderConnection,
    connection_schema,
    create_connection_schema,
    update_connection_schema,
)
from nemo_helix_plugin.models.types import ModelCapability, ModelMetadata, ModelModality
from nemo_helix_plugin.models.types import PatchModelProviderRequest as PatchModelProviderRequest
from nhx.common.api.filter import ComparisonOperation, FilterOperation, FilterOperator, LogicalOperation
from nhx.common.auth import AuthContext
from nhx.common.entities import Filter, constants
from nhx.common.entities.utils import get_random_id
from nhx.common.entities.values import DatetimeFilter, NumberFilter, StringFilter, map_entity_field
from nhx.common.inference import InferenceParams
from nhx.core.models.constants import (
    FILESET_REF_MAX_LEN,
    FILESET_REF_MIN_LEN,
    FILESET_REF_PATTERN,
    FILESET_REF_PATTERN_DESCRIPTION,
    MODEL_REF_MAX_LEN,
    MODEL_REF_PATTERN_DESCRIPTION,
    RESOURCE_LOOKUP_NAME_PATTERN,
    RESOURCE_LOOKUP_NAME_PATTERN_DESCRIPTION,
    is_valid_model_ref,
)
from pydantic import AnyUrl, BaseModel, ConfigDict, Field, field_validator, model_validator

# NAME_PATTERN uses lookaround; rust-regex cannot compile it.
ENTITY_NAME_CONFIG = ConfigDict(regex_engine="python-re")

# Request-body config: reject unknown fields so plugin-style params (e.g. executor)
# sent to a model deployment endpoint fail loudly instead of being silently ignored.
REQUEST_CONFIG = ConfigDict(regex_engine="python-re", extra="forbid")


def fileset_ref_field(default: Any, description: str):
    """Field for a fileset reference: ``name`` or ``workspace/name``."""
    return Field(
        default,
        description=f"{description} {FILESET_REF_PATTERN_DESCRIPTION}",
        min_length=FILESET_REF_MIN_LEN,
        max_length=FILESET_REF_MAX_LEN,
        pattern=FILESET_REF_PATTERN,
    )


def stored_fileset_field(default: Any, description: str):
    """Fileset read back from storage.

    Create and update requests use ``fileset_ref_field``. Rows written earlier can
    still hold a URL or a ``fileset://`` reference, and those reads must succeed.
    """
    return Field(default, description=f"{description} {FILESET_REF_PATTERN_DESCRIPTION}")


FilesetRefStr = Annotated[
    str,
    Field(
        min_length=FILESET_REF_MIN_LEN,
        max_length=FILESET_REF_MAX_LEN,
        pattern=FILESET_REF_PATTERN,
    ),
]


def get_model_id(prefix: str) -> str:
    """Generate a unique model ID with the given prefix."""
    return get_random_id(prefix).lower()


# ============================================================================
# Value Types
# ============================================================================


class ModelPrecision(str, Enum):
    """Type of model precision.

    ## Values
    - `"int8"` - 8-bit integer precision
    - `"bf16"` - Brain floating point precision
    - `"fp16"` - 16-bit floating point precision
    - `"fp32"` - 32-bit floating point precision
    - `"fp8-mixed"` - Mixed 8-bit floating point precision available on Hopper and later architectures.
    - `"bf16-mixed"` - Mixed Brain floating point precision
    """

    INT8 = "int8"
    BF16 = "bf16"
    FP16 = "fp16"
    FP32 = "fp32"
    FP8_MIXED = "fp8-mixed"
    BF16_MIXED = "bf16-mixed"


class FinetuningType(str, Enum):
    """Finetuning types."""

    LORA_MERGED = "lora_merged"
    ALL_WEIGHTS = "all_weights"

    LAST_LAYER = "last_layer"
    TOP_LAYERS = "top_layers"
    GRADUAL_UNFREEZING = "gradual_unfreezing"
    BIAS_ONLY = "bias_only"  # BitFit
    ATTENTION_ONLY = "attention_only"

    LORA = "lora"
    QLORA = "qlora"
    ADALORA = "adalora"
    DORA = "dora"
    LORA_PLUS = "lora_plus"

    PROMPT_TUNING = "prompt_tuning"
    PREFIX_TUNING = "prefix_tuning"
    P_TUNING = "p_tuning"
    P_TUNING_V2 = "p_tuning_v2"
    SOFT_PROMPT = "soft_prompt"

    PPO = "ppo"
    DPO = "dpo"
    CDPO = "cdpo"
    IPO = "ipo"
    ORPO = "orpo"
    KTO = "kto"
    RRHF = "rrhf"
    GRPO = "grpo"


class MoEConfig(BaseModel):
    """Mixture of Experts configuration."""

    num_experts: int = Field(description="Total number of routed experts (sharded by EP)")
    num_experts_per_tok: int = Field(description="Number of experts activated per token (top-k routing)")
    num_expert_layers: int = Field(description="Number of layers with MoE")
    expert_ffn_size: Optional[int] = Field(
        default=None, description="FFN size for experts (if different from main FFN)"
    )
    num_shared_experts: int = Field(default=0, description="Number of shared experts (replicated, not sharded by EP)")
    shared_expert_ffn_size: Optional[int] = Field(
        default=None, description="FFN size for shared experts (if different from expert_ffn_size)"
    )
    expert_latent_size: Optional[int] = Field(
        default=None,
        description="Width the routed experts run in when narrower than hidden_size (latent MoE).",
    )


class MambaConfig(BaseModel):
    """Mamba/State Space Model configuration."""

    is_hybrid: bool = Field(description="Whether model is Mamba-Transformer hybrid")
    num_mamba_layers: int = Field(description="Number of Mamba/SSM layers")
    num_attention_layers: int = Field(default=0, description="Number of attention layers (for hybrids)")
    num_mlp_layers: int = Field(
        default=0, description="Number of standalone MLP layers (for interleaved architectures)"
    )
    state_size: int = Field(default=16, description="SSM state expansion factor (d_state)")
    conv_kernel: int = Field(default=4, description="Convolution kernel size for Mamba (d_conv)")


class SlidingWindowConfig(BaseModel):
    """Sliding window attention configuration."""

    window_size: int = Field(description="Sliding window size (attends to last N tokens)")


class ToolCallConfig(BaseModel):
    """Configuration for tool calling support in NIM deployments."""

    tool_call_parser: Optional[str] = Field(
        default=None,
        description="Name of the tool call parser to use (e.g., 'openai', 'hermes', 'pythonic', 'llama3_json', 'mistral').",
        max_length=constants.MAX_LENGTH_255,
    )
    tool_call_plugin: Optional[str] = Field(
        default=None,
        description="Reference to a fileset containing the custom tool call plugin Python file. "
        "Expected format: '{workspace}/{fileset_name}'. The fileset is mounted separately from "
        "the model checkpoint at deployment time.",
        max_length=constants.MAX_LENGTH_255,
    )
    auto_tool_choice: Optional[bool] = Field(
        default=None,
        description="Whether to enable automatic tool choice. When enabled, the model can decide to call tools "
        "without explicit user instruction.",
    )


class LinearLayerSpec(BaseModel):
    """Specification for a single linear layer in the model."""

    name: str = Field(description="Module name (e.g., 'model.layers.0.self_attn.q_proj')")
    in_features: int = Field(description="Input feature dimension")
    out_features: int = Field(description="Output feature dimension")


class ModelSpec(BaseModel):
    """Detailed specification for a model."""

    context_size: Optional[int] = Field(None, description="Context window size")
    num_virtual_tokens: Optional[int] = Field(None, description="Number of virtual tokens for prompt tuning")
    is_chat: Optional[bool] = Field(None, description="Whether this is a chat model")
    head_type: Literal["causal_lm", "embedding", "cross_encoder", "unknown"] = Field(
        default="unknown",
        description="Task-specific head persisted in the checkpoint.",
    )
    is_embedding_model: bool = Field(
        False,
        description="Deprecated compatibility alias for head_type == 'embedding'.",
        json_schema_extra={"deprecated": True},
    )

    @model_validator(mode="after")
    def _sync_head_type_and_embedding_alias(self) -> Self:
        if self.head_type in ("causal_lm", "embedding", "cross_encoder"):
            self.is_embedding_model = self.head_type == "embedding"
            return self
        if self.is_embedding_model:
            self.head_type = "embedding"
        return self

    # Basic model information
    checkpoint_model_name: str = Field(description="Checkpoint Model identifier or model path")
    family: str = Field(description="Model architecture family (e.g., 'llama', 'mixtral', 'gpt2')")
    architectures: Optional[list[str]] = Field(
        default=None,
        description="Architectures declared in the checkpoint's top-level config.json. For a multimodal "
        "checkpoint this names the whole model (e.g., 'NemotronH_Omni_Reasoning_V3'), while the other fields "
        "describe its language model.",
    )

    # Architecture dimensions
    num_layers: int = Field(description="Number of transformer layers")
    hidden_size: int = Field(description="Hidden dimension size")
    num_attention_heads: int = Field(description="Number of attention heads")
    num_kv_heads: int = Field(description="Number of key-value heads (for GQA/MQA)")
    ffn_hidden_size: int = Field(description="FFN intermediate size")
    vocab_size: int = Field(description="Vocabulary size")

    # Model properties
    tied_embeddings: bool = Field(description="Whether embeddings are tied")
    gated_mlp: bool = Field(description="Whether MLP uses gated activation")
    base_num_parameters: int = Field(description="Total model parameters")
    precision: str = Field(description="Model precision (e.g., 'float16', 'bfloat16', 'float32', 'int8', 'int4')")

    # Optional configurations
    moe_config: Optional[MoEConfig] = Field(default=None, description="MoE configuration if applicable")
    mamba_config: Optional[MambaConfig] = Field(default=None, description="Mamba/SSM configuration if applicable")
    sliding_window_config: Optional[SlidingWindowConfig] = Field(
        default=None, description="Sliding window attention config if applicable"
    )
    has_vision_tower: bool = Field(
        default=False,
        description="True when the checkpoint config contains a vision tower.",
    )
    vision_patch_size: Optional[int] = Field(
        default=None,
        description="Side length, in pixels, of one image token. Read from the checkpoint vision config as "
        "patch_size times the spatial merge. None when the checkpoint does not declare a patch size.",
    )
    vision_processor_keys: list[str] | None = Field(
        default=None,
        description="Keys in the image processor's config file (processor_config.json or preprocessor_config.json). "
        "A job's processor_arguments are checked against these. None for a text checkpoint, a checkpoint "
        "without a processor config, or a spec registered before this field.",
    )
    has_audio_tower: bool = Field(
        default=False,
        description="True when the checkpoint config contains an audio tower.",
    )
    num_experts: Optional[int] = Field(
        default=None,
        description="Routed expert count when the checkpoint declares more than one. None for a dense model.",
    )
    num_nextn_predict_layers: Optional[int] = Field(
        default=None,
        description="Multi-token prediction depth declared by the checkpoint. None when the config has no such field.",
    )

    # LoRA-specific metadata (pre-computed to avoid model instantiation)
    linear_layers: Optional[list[LinearLayerSpec]] = Field(
        default=None,
        description="List of all linear/Conv1D layers with their dimensions. "
        "Used for LoRA parameter estimation without requiring model instantiation. "
        "Each entry contains the module name, in_features, and out_features.",
    )

    # Deployment configuration
    chat_template: Optional[str] = Field(
        default=None,
        description="Jinja2 chat template string for the model. Used by NIM to format chat completions. "
        "If not set, the model's built-in tokenizer template is used.",
    )
    tool_call_config: Optional[ToolCallConfig] = Field(
        default=None,
        description="Tool calling configuration for NIM deployments. Controls how the model handles "
        "function/tool calling in chat completions.",
    )

    # GPU requirements (auto-calculated)
    minimum_gpus_all_weights: Optional[int] = Field(
        default=None,
        description="Minimum GPUs required for full fine-tuning using default configurations.",
    )
    minimum_gpus_lora: Optional[int] = Field(
        default=None,
        description="Minimum GPUs required for LoRA fine-tuning using default configurations.",
    )

    def model_precision(self) -> ModelPrecision:
        """
        Convert the precision string to ModelPrecision enum.

        Returns:
            ModelPrecision enum value corresponding to the stored precision string.

        Raises:
            ValueError: If the precision string cannot be mapped to a ModelPrecision enum value.
        """
        precision_map = {
            "bf16-mixed": ModelPrecision.BF16_MIXED,
            "bf16": ModelPrecision.BF16,
            "bfloat16": ModelPrecision.BF16,
            "float16": ModelPrecision.FP16,
            "float32": ModelPrecision.FP32,
            "fp16": ModelPrecision.FP16,
            "fp32": ModelPrecision.FP32,
            "fp8-mixed": ModelPrecision.FP8_MIXED,
            "int4": ModelPrecision.INT8,  # Map int4 to int8 as int4 is not in the enum
            "int8": ModelPrecision.INT8,
        }

        if self.precision in precision_map:
            return precision_map[self.precision]

        return ModelPrecision.BF16


class Lora(BaseModel):
    alpha: Optional[int] = Field(None, description="Alpha scaling used for this adapter")
    rank: int = Field(..., description="LoRA Rank")


class APIEndpointData(BaseModel):
    """Data about an inference endpoint."""

    url: Optional[AnyUrl] = Field(None, description="Endpoint URL")
    model_id: Optional[str] = Field(None, description="Model identifier at the endpoint")
    api_key: Optional[str] = Field(None, description="API key for authentication")
    format: Optional[str] = Field(None, description="API format (e.g., openai, nvidia)")


class PromptData(BaseModel):
    """Configuration for prompt engineering."""

    system_prompt: Optional[str] = Field(None, description="System prompt template")
    icl_few_shot_examples: Optional[str] = Field(None, description="In-context learning examples")

    inference_params: Optional[InferenceParams] = Field(
        default=None, description="Inference parameters that should be overridden."
    )

    system_prompt_template: Optional[str] = Field(
        default=None,
        title="System Prompt Template",
        description="The template which will be used to compile the final prompt used for prompting the LLM. Currently supports only {{icl_few_shot_examples}}",
    )


# ============================================================================
# Base Models
# ============================================================================


class ModelEntityBaseModel(BaseModel, ABC):
    """Base model for all Models service domain objects."""

    model_config = ENTITY_NAME_CONFIG

    id: str = Field(..., description="Autogenerated id")
    name: str = Field(
        description=f"Name of the entity. Name/workspace combo must be unique across all entities. {constants.NAME_PATTERN_DESCRIPTION}",
        max_length=constants.NAME_MAX_LENGTH,
        pattern=constants.NAME_PATTERN,
        examples=["llama-3.1-8b", "my-custom-model"],
    )
    workspace: str = Field(
        description=f"The workspace of the entity. {constants.REGEX_WORD_CHARACTER_DOT_DASH_DESCRIPTION}",
        max_length=constants.MAX_LENGTH_255,
        pattern=constants.REGEX_WORD_CHARACTER_DOT_DASH,
    )
    project: Optional[str] = Field(
        default=None,
        description="The URN of the project associated with this entity.",
        max_length=constants.MAX_LENGTH_255,
        pattern=constants.REGEX_WORD_CHARACTER_DOT_DASH_SLASH,
    )
    created_at: datetime = Field(..., description="The timestamp of model entity creation")
    updated_at: datetime = Field(..., description="The timestamp of the last model entity update")


# ============================================================================
# ModelProvider Schemas
# ============================================================================

_AUTH_HEADER_FORMAT_DESCRIPTION = (
    "Literal header format controlling how the API key secret is sent to the upstream. "
    "Must contain exactly one `<auth_secret>` placeholder, which is replaced with the "
    "resolved secret value at request time. It is plain text, not a template: no `{` or `}` "
    "characters or line breaks are allowed. The legacy `{{ auth_secret }}` spelling is still accepted. "
    "Example: `'X-Api-Key: <auth_secret>'`. "
    "If not set, defaults to `'Authorization: Bearer <auth_secret>'`."
)


# ``auth_header_format`` is NOT a template engine input. It must be literal text around exactly one
# ``<auth_secret>`` placeholder (the legacy ``{{ auth_secret }}`` spelling is still accepted for
# providers stored before ``<auth_secret>`` existed); no other ``{``/``}`` characters (and no CR/LF)
# are allowed. The header is built by plain string substitution, so user input is never evaluated.
_AUTH_SECRET_PLACEHOLDER_RE = re.compile(r"<auth_secret>|\{\{[ \t]*auth_secret[ \t]*\}\}")
_AUTH_HEADER_FORBIDDEN_CHARS = frozenset("{}\r\n")


def _validate_auth_header_format(v: str | None) -> str | None:
    """Validate an ``auth_header_format`` value.

    The value is literal text with exactly one ``<auth_secret>`` placeholder (or the legacy
    ``{{ auth_secret }}``, with optional whitespace inside the braces) and no other template syntax. It is never evaluated by a template
    engine; the proxy substitutes the secret with plain string concatenation. The result must also
    have the ``<Header-Name>: <Header-Value>`` shape the IGW proxy splits on ``": "``.
    """
    if v is None:
        return v
    # Splitting on the placeholder yields [prefix, suffix] iff it appears exactly once.
    parts = _AUTH_SECRET_PLACEHOLDER_RE.split(v)
    if len(parts) != 2 or any(_AUTH_HEADER_FORBIDDEN_CHARS.intersection(part) for part in parts):
        raise ValueError(
            "auth_header_format must contain exactly one placeholder: '<auth_secret>' "
            "(or the legacy '{{ auth_secret }}'), and no '{' or '}' characters or line breaks otherwise"
        )
    rendered = parts[0] + "__AUTH_SECRET__" + parts[1]
    header_name, sep, header_value = rendered.partition(": ")
    if not sep or not header_name.strip() or not header_value.strip():
        raise ValueError("auth_header_format must render to '<Header-Name>: <Header-Value>'")
    return v


def _validate_host_url(v: str) -> str:
    """Require a provider ``host_url`` to have an ``http(s)://`` scheme AND a hostname.

    A bare host like ``"inference-api.nvidia.com"`` (or a hostless
    ``"https:inference-api.nvidia.com"`` / ``"https://"``) fails later at model
    discovery with an opaque 502, so we reject it up front with a clear 4xx.
    Wired onto the create/upsert request schemas only — NOT the response
    ``ModelProvider`` schema, which is rebuilt from stored rows on every read, so
    validating there would 500 reads of providers persisted before this check.
    """
    parsed = urlparse(v)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise ValueError(f"Model provider host_url must include a scheme (http:// or https://); got '{v}'")
    return v


class ModelProviderStatus(str, Enum):
    """Status enum for ModelProvider objects."""

    UNKNOWN = "UNKNOWN"
    CREATED = "CREATED"
    PENDING = "PENDING"
    READY = "READY"
    ERROR = "ERROR"
    DELETING = "DELETING"
    DELETED = "DELETED"
    LOST = "LOST"


class ServedModelMapping(BaseModel):
    """Mapping between a Model Entity and how it's served by this provider."""

    model_entity_id: str = Field(
        description="Model Entity identifier as workspace/name (e.g., 'my-ws/my-model')",
        max_length=constants.MAX_LENGTH_255,
    )
    served_model_name: str = Field(
        description="The actual model name to send to the backend endpoint in the 'model' field",
        max_length=constants.MAX_LENGTH_255,
    )


class ModelProvider(ModelEntityBaseModel, ModelProviderConnection):
    """
    A ModelProvider defines a reachable network endpoint that provides an inference
    service for one or more Model Entities. Examples of Model Providers include
    OpenAI, NIMs, Bedrock, NVIDIA Build, etc. A ModelProvider may be provisioned
    automatically by Models Controller for ModelDeployments, or it may be provisioned
    manually by an end user for an endpoint that does not have its lifecycle managed
    by models service (like an external provider.)

    The unique identifier for a ModelProvider is the combination of workspace/name.
    """

    model_config = ConfigDict(regex_engine="python-re", json_schema_extra=connection_schema)

    id: str = Field(
        default_factory=lambda: get_model_id("modelprovider"), description="Unique identifier for the model provider"
    )
    db_version: int | None = Field(
        default=None, description="Entity revision used to condition discovery status updates.", ge=1
    )
    description: Optional[str] = Field(
        default=None,
        description="Optional description of the model provider",
        max_length=1000,
    )
    host_url: str | None = Field(
        default=None,
        description="Legacy network endpoint URL for the model provider",
        max_length=2048,
    )
    api_key_secret_name: Optional[str] = Field(
        default=None,
        description="Reference to the API key stored in Secrets service",
        max_length=constants.MAX_LENGTH_255,
    )
    served_models: Optional[List[ServedModelMapping]] = Field(
        default_factory=list,
        description="List of models served by this provider with routing information for IGW",
    )
    enabled_models: Optional[List[str]] = Field(
        default=None,
        description="Optional list of specific models to enable from this provider. If not set, all discovered models are enabled.",
    )
    status: ModelProviderStatus = Field(
        default=ModelProviderStatus.UNKNOWN,
        description="Current status of the model provider, populated by models service",
    )
    status_message: str = Field(
        default="",
        description="Detailed status message, populated by models service",
        max_length=1000,
    )
    default_extra_body: Optional[Dict[str, Any]] = Field(
        default=None,
        description="Default body parameters for inference requests. Can be overridden by user requests.",
    )
    default_extra_headers: Optional[Dict[str, str]] = Field(
        default=None,
        description="Default headers for inference requests. Can be overridden by user requests.",
    )
    required_extra_body: Optional[Dict[str, Any]] = Field(
        default=None,
        description="Required body parameters for inference requests. Cannot be overridden by user requests.",
    )
    required_extra_headers: Optional[Dict[str, str]] = Field(
        default=None,
        description="Required headers for inference requests. Cannot be overridden by user requests.",
    )
    model_deployment_id: Optional[str] = Field(
        default=None,
        description="Optional reference to the ModelDeployment ID if this provider was auto-created for a deployment",
        max_length=constants.MAX_LENGTH_255,
    )
    model_deployment_uid: str | None = Field(
        default=None,
        min_length=1,
        max_length=constants.MAX_LENGTH_255,
        description="Immutable ID of the deployment version that registered this provider.",
    )
    auth_context: Optional[AuthContext] = Field(default=None, description="Auth context captured at provider creation.")
    auth_header_format: Optional[str] = Field(
        default=None,
        description=_AUTH_HEADER_FORMAT_DESCRIPTION,
        max_length=1024,
    )
    # Deliberately no ``auth_header_format`` validator on this response model: providers stored before
    # the format was restricted must still load for get/list. The request models validate on write and
    # the gateway re-validates at use time.
    calls_back_as_caller: bool = Field(
        default=False,
        description=(
            "For a router that calls models back through the gateway on its caller's behalf. The gateway sends it this "
            "provider's stored key and a caller context, the caller's credential sealed so only the gateway can read it, "
            "and acts as the caller on each call back that returns the context. A call back with the stored key and no "
            "context is refused."
        ),
    )


class ModelProviderSort(StrEnum):
    """Sort fields for ModelProvider queries."""

    NAME_ASC = "name"
    NAME_DESC = "-name"
    CREATED_AT_ASC = "created_at"
    CREATED_AT_DESC = "-created_at"
    UPDATED_AT_ASC = "updated_at"
    UPDATED_AT_DESC = "-updated_at"
    STATUS_ASC = "status"
    STATUS_DESC = "-status"


class CreateModelProviderRequest(ModelProviderConnection):
    """Request model for creating a ModelProvider."""

    model_config = ConfigDict(regex_engine="python-re", json_schema_extra=create_connection_schema)

    @model_validator(mode="after")
    def validate_backend_connection(self) -> Self:
        self.validate_connection()
        if isinstance(self.connection_config, GenericHTTPBackendConfig):
            _validate_host_url(self.http_config.host_url)
            _validate_auth_header_format(self.http_config.auth_header_format)
        return self

    name: str = Field(
        description=f"Name of the model provider. {constants.NAME_PATTERN_DESCRIPTION}",
        max_length=constants.NAME_MAX_LENGTH,
        pattern=constants.NAME_PATTERN,
        examples=["my-nim-provider", "openai-endpoint"],
    )
    project: Optional[str] = Field(
        default=None,
        description="The URN of the project associated with this model provider",
        max_length=constants.MAX_LENGTH_255,
        pattern=constants.REGEX_WORD_CHARACTER_DOT_DASH_SLASH,
    )
    description: Optional[str] = Field(
        default=None,
        description="Optional description of the model provider",
        max_length=1000,
    )
    api_key_secret_name: Optional[str] = Field(
        default=None,
        description="Reference to an API key secret stored in the Secrets service. "
        "Create the secret first via secrets API, then pass the secret name here.",
        max_length=constants.MAX_LENGTH_255,
    )
    enabled_models: Optional[List[str]] = Field(
        default=None, description="Optional list of specific models to enable from this provider"
    )
    default_extra_body: Optional[Dict[str, Any]] = Field(
        default=None,
        description="Default body parameters for inference requests. Can be overridden by user requests.",
    )
    default_extra_headers: Optional[Dict[str, str]] = Field(
        default=None,
        description="Default headers for inference requests. Can be overridden by user requests.",
    )
    required_extra_body: Optional[Dict[str, Any]] = Field(
        default=None,
        description="Required body parameters for inference requests. Cannot be overridden by user requests.",
    )
    required_extra_headers: Optional[Dict[str, str]] = Field(
        default=None,
        description="Required headers for inference requests. Cannot be overridden by user requests.",
    )
    model_deployment_id: Optional[str] = Field(
        default=None,
        description="Optional reference to the ModelDeployment ID if this provider is being auto-created for a deployment",
        max_length=constants.MAX_LENGTH_255,
    )
    model_deployment_uid: str | None = Field(
        default=None,
        min_length=1,
        max_length=constants.MAX_LENGTH_255,
        description="Immutable ID of the deployment version that registered this provider.",
    )
    status: Optional[ModelProviderStatus] = Field(default=None, description="Status of the model provider")
    status_message: Optional[str] = Field(
        default=None,
        description="Status message",
        max_length=1000,
    )
    auth_header_format: Optional[str] = Field(
        default=None,
        description=_AUTH_HEADER_FORMAT_DESCRIPTION,
        max_length=1024,
    )
    calls_back_as_caller: bool = Field(
        default=False,
        description=(
            "For a router that calls models back through the gateway on its caller's behalf. The gateway sends it this "
            "provider's stored key and a caller context, the caller's credential sealed so only the gateway can read it, "
            "and acts as the caller on each call back that returns the context. A call back with the stored key and no "
            "context is refused."
        ),
    )

    @field_validator("auth_header_format")
    @classmethod
    def validate_auth_header_format(cls, v: str | None) -> str | None:
        return _validate_auth_header_format(v)

    @field_validator("host_url")
    @classmethod
    def validate_host_url(cls, v: str | None) -> str | None:
        return _validate_host_url(v) if v is not None else None


class UpsertModelProviderRequest(ModelProviderConnection):
    """Request model for upserting a ModelProvider (PUT /apis/models/v2/workspaces/{workspace}/providers/{name}).

    Settings you leave out go back to their defaults, except calls_back_as_caller and status, which
    keep their current value. Use PATCH to change only some settings.
    """

    model_config = ConfigDict(regex_engine="python-re", json_schema_extra=update_connection_schema)

    @model_validator(mode="after")
    def validate_backend_connection(self) -> Self:
        self.validate_connection(allow_mirrors=True)
        if isinstance(self.connection_config, GenericHTTPBackendConfig) and not (
            self.backend_config is not None and self.has_legacy_connection
        ):
            _validate_host_url(self.http_config.host_url)
            _validate_auth_header_format(self.http_config.auth_header_format)
        return self

    project: Optional[str] = Field(
        default=None,
        description="The URN of the project associated with this model provider",
        max_length=constants.MAX_LENGTH_255,
        pattern=constants.REGEX_WORD_CHARACTER_DOT_DASH_SLASH,
    )
    description: Optional[str] = Field(
        default=None,
        description="Optional description of the model provider",
        max_length=1000,
    )
    api_key_secret_name: Optional[str] = Field(
        default=None,
        description="Reference to an API key secret stored in the Secrets service. "
        "Create the secret first via secrets API, then pass the secret name here.",
        max_length=constants.MAX_LENGTH_255,
    )
    enabled_models: Optional[List[str]] = Field(
        default=None, description="Optional list of specific models to enable from this provider"
    )
    default_extra_body: Optional[Dict[str, Any]] = Field(
        default=None,
        description="Default body parameters for inference requests. Can be overridden by user requests.",
    )
    default_extra_headers: Optional[Dict[str, str]] = Field(
        default=None,
        description="Default headers for inference requests. Can be overridden by user requests.",
    )
    required_extra_body: Optional[Dict[str, Any]] = Field(
        default=None,
        description="Required body parameters for inference requests. Cannot be overridden by user requests.",
    )
    required_extra_headers: Optional[Dict[str, str]] = Field(
        default=None,
        description="Required headers for inference requests. Cannot be overridden by user requests.",
    )
    model_deployment_id: Optional[str] = Field(
        default=None,
        description="Optional reference to the ModelDeployment ID if this provider is associated with a deployment",
        max_length=constants.MAX_LENGTH_255,
    )
    status: Optional[ModelProviderStatus] = Field(default=None, description="Status of the model provider")
    status_message: Optional[str] = Field(
        default=None,
        description="Status message",
        max_length=1000,
    )
    auth_header_format: Optional[str] = Field(
        default=None,
        description=_AUTH_HEADER_FORMAT_DESCRIPTION,
        max_length=1024,
    )
    calls_back_as_caller: Optional[bool] = Field(
        default=None,
        description=(
            "For a router that calls models back through the gateway on its caller's behalf. The gateway sends it this "
            "provider's stored key and a caller context, the caller's credential sealed so only the gateway can read it, "
            "and acts as the caller on each call back that returns the context. A call back with the stored key and no "
            "context is refused. Left unset, an update keeps the provider's current setting."
        ),
    )


class UpdateModelProviderStatusRequest(BaseModel):
    """Request model for updating ModelProvider status and autodiscovery fields.

    This endpoint supports partial updates for fields managed by Models Controller.
    """

    expected_db_version: int | None = Field(
        default=None,
        description="Apply only if the provider still has this entity revision; otherwise return 409.",
        ge=1,
    )

    model_deployment_id: Optional[str] = Field(
        default=None,
        description="Reference to the ModelDeployment ID if this provider is associated with a deployment",
        max_length=constants.MAX_LENGTH_255,
    )
    served_models: Optional[List[ServedModelMapping]] = Field(
        default=None, description="List of models served by this provider with routing information for IGW"
    )
    status: Optional[ModelProviderStatus] = Field(default=None, description="Status of the model provider")
    status_message: Optional[str] = Field(
        default=None,
        description="Status message. If status is provided without status_message, defaults to empty string.",
        max_length=1000,
    )


class GetModelProviderRequest(BaseModel):
    """Request model for getting a ModelProvider."""

    workspace: str = Field(
        description=f"The workspace of the model provider. {constants.REGEX_WORD_CHARACTER_DOT_DASH_DESCRIPTION}",
        max_length=constants.MAX_LENGTH_255,
        pattern=constants.REGEX_WORD_CHARACTER_DOT_DASH,
    )
    name: str = Field(
        description=f"Name of the model provider. {RESOURCE_LOOKUP_NAME_PATTERN_DESCRIPTION}",
        max_length=constants.MAX_LENGTH_255,
        pattern=RESOURCE_LOOKUP_NAME_PATTERN,
    )


class ListModelProvidersRequest(BaseModel):
    """Request model for listing ModelProviders.

    Supports both:
    - GET /apis/models/v2/workspaces/{workspace}/providers (lists by workspace)
    - GET /apis/models/v2/workspaces/{workspace}/providers (lists all when workspace is omitted)
    """

    workspace: Optional[str] = Field(
        default=None,
        description=f"Optional workspace to filter model providers. If not provided, lists all workspaces. {constants.REGEX_WORD_CHARACTER_DOT_DASH_DESCRIPTION}",
        max_length=constants.MAX_LENGTH_255,
        pattern=constants.REGEX_WORD_CHARACTER_DOT_DASH,
    )
    project: Optional[str] = Field(
        default=None,
        description="Optional project URN to filter model providers",
        max_length=constants.MAX_LENGTH_255,
        pattern=constants.REGEX_WORD_CHARACTER_DOT_DASH_SLASH,
    )
    status: Optional[ModelProviderStatus] = Field(
        default=None, description="Optional status to filter model providers (e.g., to list healthy ModelProviders)"
    )
    models: Optional[List[str]] = Field(
        default=None,
        description="Optional list of model names to discover ModelProviders based on the models they're advertising",
    )


class DeleteModelProviderRequest(BaseModel):
    """Request model for deleting a ModelProvider."""

    workspace: str = Field(
        description=f"The workspace of the model provider. {constants.REGEX_WORD_CHARACTER_DOT_DASH_DESCRIPTION}",
        max_length=constants.MAX_LENGTH_255,
        pattern=constants.REGEX_WORD_CHARACTER_DOT_DASH,
    )
    name: str = Field(
        description=f"Name of the model provider. {RESOURCE_LOOKUP_NAME_PATTERN_DESCRIPTION}",
        max_length=constants.MAX_LENGTH_255,
        pattern=RESOURCE_LOOKUP_NAME_PATTERN,
    )


# ============================================================================
# Prompt Schemas
# ============================================================================


class PromptMessageRole(StrEnum):
    """Role of a message author in a chat prompt.

    Follows the OpenAI chat schema the Inference Gateway speaks
    (``/v1/chat/completions``).
    """

    SYSTEM = "system"
    DEVELOPER = "developer"
    USER = "user"
    ASSISTANT = "assistant"


class PromptMessage(BaseModel):
    """A single templated message in a chat prompt.

    ``content`` is a Jinja2 template body that may reference the prompt's
    declared ``input_variables`` (e.g. ``{{ topic }}``).
    """

    role: PromptMessageRole = Field(description="The role of the message author.")
    content: str = Field(description="Templated message content. May contain template variables.")


class FunctionDefinition(BaseModel):
    """An OpenAI-compatible function definition for tool calling.

    Mirrors the ``function`` object the Inference Gateway forwards to
    OpenAI-compatible backends.
    """

    name: str = Field(
        description="The name of the function to be called.",
        max_length=constants.MAX_LENGTH_255,
    )
    description: Optional[str] = Field(
        default=None,
        description="A description of what the function does, used by the model to decide when and how to call it.",
    )
    parameters: Optional[Dict[str, Any]] = Field(
        default=None,
        description="The parameters the function accepts, described as a JSON Schema object.",
    )
    strict: Optional[bool] = Field(
        default=None,
        description="Whether to enforce strict schema adherence when generating the function call.",
    )


class ChatCompletionTool(BaseModel):
    """An OpenAI-compatible tool definition (currently always a function tool)."""

    type: Literal["function"] = Field(
        description="The type of the tool. Currently only 'function' is supported.",
    )
    function: FunctionDefinition = Field(description="The function definition for this tool.")


class Prompt(ModelEntityBaseModel):
    """A reusable, stored chat prompt.

    A Prompt captures the messages, declared template variables, optional tool
    definitions, and default inference parameters needed to invoke a model
    through the Inference Gateway. The unique identifier is workspace/name.
    """

    id: str = Field(
        default_factory=lambda: get_model_id("prompt"),
        description="Unique identifier for the prompt.",
    )
    description: Optional[str] = Field(
        default=None,
        description="Optional description of the prompt.",
        max_length=1000,
    )
    messages: List[PromptMessage] = Field(
        default_factory=list,
        description="Ordered list of chat messages that make up the prompt.",
    )
    input_variables: List[str] = Field(
        default_factory=list,
        description="Names of the Jinja2 template variables the prompt expects.",
    )
    tools: Optional[List[ChatCompletionTool]] = Field(
        default=None,
        description="Optional OpenAI-compatible tool definitions to send with the prompt.",
    )
    tool_choice: Optional[Union[str, Dict[str, Any]]] = Field(
        default=None,
        description="Controls which (if any) tool is called: 'none', 'auto', 'required', or a named-tool object.",
    )
    response_format: Optional[Dict[str, Any]] = Field(
        default=None,
        description="Optional OpenAI-compatible response_format, e.g. a json_schema structured-output spec.",
    )
    inference_params: Optional[InferenceParams] = Field(
        default=None,
        description="Optional default model and sampling parameters (temperature, top_p, max_tokens, ...).",
    )
    tags: List[str] = Field(
        default_factory=list,
        description="Optional free-form tags for organizing prompts.",
    )


class PromptSort(StrEnum):
    """Sort fields for Prompt queries."""

    NAME_ASC = "name"
    NAME_DESC = "-name"
    CREATED_AT_ASC = "created_at"
    CREATED_AT_DESC = "-created_at"
    UPDATED_AT_ASC = "updated_at"
    UPDATED_AT_DESC = "-updated_at"


class CreatePromptRequest(BaseModel):
    """Request model for creating a Prompt."""

    model_config = ENTITY_NAME_CONFIG

    name: str = Field(
        description=f"Name of the prompt. {constants.NAME_PATTERN_DESCRIPTION}",
        max_length=constants.NAME_MAX_LENGTH,
        pattern=constants.NAME_PATTERN,
        examples=["support-bot-system", "summarizer"],
    )
    project: Optional[str] = Field(
        default=None,
        description="The URN of the project associated with this prompt.",
        max_length=constants.MAX_LENGTH_255,
        pattern=constants.REGEX_WORD_CHARACTER_DOT_DASH_SLASH,
    )
    description: Optional[str] = Field(default=None, max_length=1000)
    messages: List[PromptMessage] = Field(default_factory=list)
    input_variables: List[str] = Field(default_factory=list)
    tools: Optional[List[ChatCompletionTool]] = Field(default=None)
    tool_choice: Optional[Union[str, Dict[str, Any]]] = Field(default=None)
    response_format: Optional[Dict[str, Any]] = Field(default=None)
    inference_params: Optional[InferenceParams] = Field(default=None)
    tags: Optional[List[str]] = Field(default=None)


class UpdatePromptRequest(BaseModel):
    """Request model for replacing a Prompt's mutable fields (full update).

    The prompt name and workspace come from the URL path and cannot be changed.
    """

    project: Optional[str] = Field(
        default=None,
        description="The URN of the project associated with this prompt.",
        max_length=constants.MAX_LENGTH_255,
        pattern=constants.REGEX_WORD_CHARACTER_DOT_DASH_SLASH,
    )
    description: Optional[str] = Field(default=None, max_length=1000)
    messages: List[PromptMessage] = Field(default_factory=list)
    input_variables: List[str] = Field(default_factory=list)
    tools: Optional[List[ChatCompletionTool]] = Field(default=None)
    tool_choice: Optional[Union[str, Dict[str, Any]]] = Field(default=None)
    response_format: Optional[Dict[str, Any]] = Field(default=None)
    inference_params: Optional[InferenceParams] = Field(default=None)
    tags: Optional[List[str]] = Field(default=None)


class GetPromptRequest(BaseModel):
    """Request model for getting a Prompt."""

    workspace: str = Field(
        description=f"The workspace of the prompt. {constants.REGEX_WORD_CHARACTER_DOT_DASH_DESCRIPTION}",
        max_length=constants.MAX_LENGTH_255,
        pattern=constants.REGEX_WORD_CHARACTER_DOT_DASH,
    )
    name: str = Field(
        description=f"Name of the prompt. {RESOURCE_LOOKUP_NAME_PATTERN_DESCRIPTION}",
        max_length=constants.MAX_LENGTH_255,
        pattern=RESOURCE_LOOKUP_NAME_PATTERN,
    )


class DeletePromptRequest(BaseModel):
    """Request model for deleting a Prompt."""

    workspace: str = Field(
        description=f"The workspace of the prompt. {constants.REGEX_WORD_CHARACTER_DOT_DASH_DESCRIPTION}",
        max_length=constants.MAX_LENGTH_255,
        pattern=constants.REGEX_WORD_CHARACTER_DOT_DASH,
    )
    name: str = Field(
        description=f"Name of the prompt. {RESOURCE_LOOKUP_NAME_PATTERN_DESCRIPTION}",
        max_length=constants.MAX_LENGTH_255,
        pattern=RESOURCE_LOOKUP_NAME_PATTERN,
    )


# ============================================================================
# Model Entity Schemas
# ============================================================================


class Adapter(BaseModel):
    model_config = ENTITY_NAME_CONFIG

    name: str = Field(
        ...,
        description=f"Name of the adapter. Name must be unique in the workspace for all Adapters and match the following regex: {constants.REGEX_WORD_CHARACTER_DOT_DASH_DESCRIPTION}",
        max_length=constants.MAX_LENGTH_255,
        pattern=constants.REGEX_WORD_CHARACTER_DOT_DASH,
        examples=["lora-adapter-v1", "my-finetune"],
    )

    workspace: str = Field(
        ...,
        description=f"Workspace of the adapter. {constants.REGEX_WORD_CHARACTER_DOT_DASH_DESCRIPTION}",
        max_length=constants.MAX_LENGTH_255,
        pattern=constants.REGEX_WORD_CHARACTER_DOT_DASH,
    )

    description: Optional[str] = Field(
        default=None,
        description="Optional description of the adapter",
        max_length=1000,
    )

    fileset: str = stored_fileset_field(
        ...,
        "Fileset where the adapter files are stored.",
    )
    finetuning_type: FinetuningType = Field(..., description="Type of finetuning (LORA, P_TUNING, etc.)")
    enabled: bool = Field(
        default=True,
        description="Whether to make this adapter available for inference post training",
    )
    lora_config: Optional[Lora] = Field(None, description="Lora configuration specifics")

    model: Optional[str] = Field(
        default=None,
        description=f"Parent model entity reference. {MODEL_REF_PATTERN_DESCRIPTION}",
        max_length=MODEL_REF_MAX_LEN,
    )

    created_at: datetime = Field(default_factory=datetime.now)
    updated_at: datetime = Field(default_factory=datetime.now)

    @field_validator("model")
    def validate_model(cls, v: str | None) -> str | None:
        if v is not None and not is_valid_model_ref(v):
            raise ValueError(MODEL_REF_PATTERN_DESCRIPTION)
        return v


class ModelEntity(ModelEntityBaseModel):
    """
    Model Entity represents a versioned model registered within the platform.
    Uses EntityBase for entity store compatibility.
    """

    project: Optional[str] = Field(
        default=None,
        description="The URN of the project associated with this model entity.",
        max_length=constants.MAX_LENGTH_255,
    )
    description: Optional[str] = Field(
        default=None,
        description="Optional description of the model.",
        max_length=1000,
    )
    spec: Optional[ModelSpec] = Field(default=None, description="Detailed specification for the model")
    metadata: Optional[ModelMetadata] = Field(
        default=None, description="Descriptive model details such as capabilities, modalities, and context length."
    )

    finetuning_type: Optional[FinetuningType] = Field(None, description="Set for full weight finetuned models")

    # TODO Replace this with Optional[Union[str, Fileset]] when fileset is accessible outside of the
    # so that a user can inline the fileset definition
    fileset: Optional[str] = stored_fileset_field(
        None,
        "A set of checkpoint files, configs, and other auxiliary info associated with this model.",
    )
    trust_remote_code: bool = Field(
        default=False,
        description="Whether to trust remote code to load this model checkpoint.",
    )
    base_model: Optional[str] = Field(
        default=None, description="Link to another model which is used as a base for the current model"
    )
    api_endpoint: Optional[APIEndpointData] = Field(
        default=None, description="Data about the inference endpoint for this model"
    )
    backend_format: Optional[BackendFormat] = Field(
        default=None,
        description=(
            "Inference API wire format expected by the backend. If unset, inference routing treats the model as "
            "OPENAI_CHAT."
        ),
        json_schema_extra={"nullable": True},
    )
    adapters: Optional[list[Adapter]] = Field(
        default=None,
        description="Adapters that have been created against this model",
    )
    prompt: Optional[PromptData] = Field(default=None, description="Configuration for prompt engineering")
    custom_fields: Dict[str, Any] = Field(default_factory=dict, description="Custom fields for additional metadata")
    ownership: Optional[Dict[str, Any]] = Field(default=None, description="Ownership information for the model")
    model_providers: List[str] = Field(
        default_factory=list,
        description="List of ModelProvider workspace/name resource names that provide inference for this Model Entity",
    )


class CreateModelEntityRequest(BaseModel):
    """Request model for creating a Model Entity."""

    model_config = ENTITY_NAME_CONFIG

    name: str = Field(
        description=f"Name of the model entity. {constants.NAME_PATTERN_DESCRIPTION}",
        max_length=constants.NAME_MAX_LENGTH,
        pattern=constants.NAME_PATTERN,
        examples=["llama-3.1-8b", "my-custom-model"],
    )
    project: Optional[str] = Field(
        default=None,
        description="The URN of the project associated with this model entity",
        max_length=constants.MAX_LENGTH_255,
        pattern=constants.REGEX_WORD_CHARACTER_DOT_DASH_SLASH,
    )
    description: Optional[str] = Field(
        default=None,
        description="Optional description of the model",
        max_length=1000,
    )
    spec: Optional[ModelSpec] = Field(
        default=None,
        description="Detailed specification for the model - Automatically generated by the platform at creation when fileset provided.",
    )
    metadata: Optional[ModelMetadata] = Field(
        default=None, description="Descriptive model details such as capabilities, modalities, and context length."
    )
    finetuning_type: Optional[FinetuningType] = Field(None, description="Set for full weight finetuned models")
    # TODO Replace this with Optional[Union[str, Fileset]] when fileset is accessible outside of the
    # so that a user can inline the fileset definition
    fileset: Optional[str] = fileset_ref_field(
        None,
        "A set of checkpoint files, configs, and other auxiliary info associated with this model.",
    )

    base_model: Optional[str] = Field(
        default=None, description="Link to another model which is used as a base for the current model"
    )
    api_endpoint: Optional[APIEndpointData] = Field(
        default=None, description="Data about the inference endpoint for this model"
    )
    backend_format: Optional[BackendFormat] = Field(
        default=None,
        description=(
            "Inference API wire format expected by the backend. If unset, inference routing treats the model as "
            "OPENAI_CHAT."
        ),
        json_schema_extra={"nullable": True},
    )
    prompt: Optional[PromptData] = Field(default=None, description="Configuration for prompt engineering")
    custom_fields: Optional[Dict[str, Any]] = Field(default=None, description="Custom fields for additional metadata")
    ownership: Optional[Dict[str, Any]] = Field(default=None, description="Ownership information for the model")
    model_providers: Optional[List[str]] = Field(
        default_factory=list,
        description="List of ModelProvider workspace/name resource names that provide inference for this Model Entity",
    )
    trust_remote_code: bool = Field(
        default=False,
        description="""Whether to trust remote code for the checkpoint.
        Some models without support in certain libraries such as Transformers require additional custom Python code to execute.
        Due to security ramifications of running arbitrary code, this can only be set to true on one of the following conditions:
        (1) the model's fileset's source is pre-approved in the platform config, or
        (2) the user creating this model is an administrator.
        """,
    )


class CreateModelAdapterRequest(BaseModel):
    """Request body for nested Adapter creation. The base model comes from the URL path, not the body."""

    model_config = ENTITY_NAME_CONFIG

    name: str = Field(
        ...,
        description=f"Name of the adapter. Name must be unique in the workspace. {constants.NAME_PATTERN_DESCRIPTION}",
        max_length=constants.NAME_MAX_LENGTH,
        pattern=constants.NAME_PATTERN,
        examples=["lora-adapter-v1", "my-finetune"],
    )

    description: Optional[str] = Field(
        default=None,
        description="Optional description of the adapter",
        max_length=1000,
    )

    fileset: str = fileset_ref_field(
        ...,
        "Location where adapter files are stored.",
    )
    finetuning_type: FinetuningType = Field(..., description="Type of finetuning (LORA, P_TUNING, etc.)")
    enabled: bool = Field(
        default=True,
        description="Whether to make this adapter available for inference post training",
    )
    lora_config: Optional[Lora] = Field(None, description="Lora configuration specifics")


class CreateAdapterRequest(CreateModelAdapterRequest):
    """Request body for Adapter creation."""

    model: str = Field(
        ...,
        max_length=MODEL_REF_MAX_LEN,
        description=(
            f"""Base model entity.
            Use `{{workspace}}/{{model_name}}` to reference a model in any workspace, or a single `{{model_name}}` resolved in the path workspace. {MODEL_REF_PATTERN_DESCRIPTION}"""
        ),
        examples=["llama-3-8b-instruct", "shared-tenant/base-llm"],
    )

    @field_validator("model")
    def validate_model(cls, v: str | None) -> str | None:
        if v is not None and not is_valid_model_ref(v):
            raise ValueError(MODEL_REF_PATTERN_DESCRIPTION)
        return v


class UpdateModelEntityRequest(BaseModel):
    """Request model for updating Model Entity metadata."""

    model_config = ENTITY_NAME_CONFIG

    description: Optional[str] = Field(
        default=None,
        description="Optional description of the model",
        max_length=1000,
    )
    spec: Optional[ModelSpec] = Field(default=None, description="Detailed specification for the model")
    metadata: Optional[ModelMetadata] = Field(
        default=None,
        description="Descriptive model details such as capabilities, modalities, and context length. Send null to clear it.",
        json_schema_extra={"nullable": True},
    )
    # TODO Replace this with Optional[Union[str, Fileset]] when fileset is accessible outside of the
    # so that a user can inline the fileset definition
    fileset: Optional[str] = fileset_ref_field(
        None,
        "A set of checkpoint files, configs, and other auxiliary info associated with this model.",
    )
    finetuning_type: Optional[FinetuningType] = Field(None, description="Set for full weight finetuned models")
    base_model: Optional[str] = Field(
        default=None, description="Link to another model which is used as a base for the current model"
    )
    api_endpoint: Optional[APIEndpointData] = Field(
        default=None, description="Data about the inference endpoint for this model"
    )
    backend_format: Optional[BackendFormat] = Field(
        default=None,
        description=(
            "Inference API wire format expected by the backend. If unset, inference routing treats the model as "
            "OPENAI_CHAT."
        ),
        json_schema_extra={"nullable": True},
    )
    prompt: Optional[PromptData] = Field(default=None, description="Configuration for prompt engineering")
    custom_fields: Optional[Dict[str, Any]] = Field(default=None, description="Custom fields for additional metadata")
    ownership: Optional[Dict[str, Any]] = Field(default=None, description="Ownership information for the model")
    model_providers: Optional[List[str]] = Field(
        default=None,
        description="List of ModelProvider workspace/name resource names that provide inference for this Model Entity",
    )
    trust_remote_code: Optional[bool] = Field(
        default=None,
        description="""Whether to trust remote code for the checkpoint.
        Some models without support in certain libraries such as Transformers require additional custom Python code to execute.
        Due to security ramifications of running arbitrary code, this can only be set to true on one of the following conditions:
        (1) the model's fileset's source is pre-approved in the platform config, or
        (2) the user creating this model is an administrator.
        """,
    )


class UpdateAdapterRequest(BaseModel):
    """Request model for updating Adapter Sub Entity metadata."""

    model_config = ENTITY_NAME_CONFIG

    description: Optional[str] = Field(
        default=None,
        description="Optional description of the adapter",
        max_length=1000,
    )

    enabled: Optional[bool] = Field(
        default=None,
        description="Whether to make this adapter available for inference post training",
    )

    fileset: Optional[str] = fileset_ref_field(
        None,
        "Updated fileset for the adapter.",
    )


class ModelEntitySortField(StrEnum):
    """Sort fields for Model Entity queries."""

    NAME_ASC = "name"
    NAME_DESC = "-name"
    CREATED_AT_ASC = "created_at"
    CREATED_AT_DESC = "-created_at"
    UPDATED_AT_ASC = "updated_at"
    UPDATED_AT_DESC = "-updated_at"


class GetModelEntityRequest(BaseModel):
    """Request model for getting a Model Entity."""

    workspace: str = Field(
        description=f"The workspace of the model entity. {constants.REGEX_WORD_CHARACTER_DOT_DASH_DESCRIPTION}",
        max_length=constants.MAX_LENGTH_255,
        pattern=constants.REGEX_WORD_CHARACTER_DOT_DASH,
    )
    name: str = Field(
        description=f"Name of the model entity. {constants.REGEX_WORD_CHARACTER_DOT_DASH_DESCRIPTION}",
        max_length=constants.MAX_LENGTH_255,
        pattern=constants.REGEX_WORD_CHARACTER_DOT_DASH,
    )


def _adapters_as_exists(operation: FilterOperation) -> FilterOperation:
    """Rewrite ``adapters`` true/false as the relationship's ``$exists`` check.

    ``adapters`` is an entity relationship, not a data field, so the generic null/not-null
    coercion doesn't apply: the entities service reads ``adapters $eq null`` as a condition on
    each adapter, which inverts the result.
    """
    if isinstance(operation, ComparisonOperation):
        if operation.field != "adapters" or operation.operator != FilterOperator.EQ:
            return operation
        value = operation.value
        if isinstance(value, str) and value.lower() in ("true", "false"):
            value = value.lower() == "true"
        if not isinstance(value, bool):
            raise ValueError("'adapters' filters take true or false")
        return operation.model_copy(update={"operator": FilterOperator.EXISTS, "value": value})
    if isinstance(operation, LogicalOperation):
        return operation.model_copy(
            update={"operations": [_adapters_as_exists(child) for child in operation.operations]}
        )
    return operation


_LIST_FILTER_FIELDS: dict[str, type[StrEnum] | None] = {
    "model_providers": None,
    "capabilities": ModelCapability,
    "input_modalities": ModelModality,
    "output_modalities": ModelModality,
}
_LIST_FILTER_FIELDS_EMPTY_WHEN_MISSING = frozenset({"model_providers"})
_METADATA_NUMBER_FILTER_FIELDS = frozenset({"context_length", "max_output_tokens", "parameter_count"})
# Metadata numbers are integers, so a fractional bound rounds to the integer bound that selects the same rows.
_INTEGER_BOUND_ROUNDING = {
    FilterOperator.GT: ROUND_FLOOR,
    FilterOperator.GTE: ROUND_CEILING,
    FilterOperator.LT: ROUND_CEILING,
    FilterOperator.LTE: ROUND_FLOOR,
}


def _invalid_filter_value(field: str, value: Any) -> ValueError:
    return ValueError(f"Invalid value {value!r} for filter field '{field}'")


def _unsupported_filter_operator(field: str, operator: FilterOperator) -> ValueError:
    return ValueError(f"{operator.value} is not supported for filter field '{field}'")


def _filter_values(field: str, value: Any) -> list[Any]:
    values = value if isinstance(value, list) else [value]
    if not values:
        raise _invalid_filter_value(field, value)
    return values


def _as_list_value(field: str, enum_type: type[StrEnum] | None, value: Any) -> str:
    if enum_type is None:
        if not isinstance(value, str) or not value:
            raise _invalid_filter_value(field, value)
        return value
    try:
        return enum_type(value).value
    except (TypeError, ValueError):
        raise _invalid_filter_value(field, value) from None


def _as_decimal(field: str, value: Any) -> Decimal:
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        raise _invalid_filter_value(field, value)
    try:
        number = Decimal(value)
    except ArithmeticError:
        raise _invalid_filter_value(field, value) from None
    if not number.is_finite() or not math.isfinite(float(number)):
        raise _invalid_filter_value(field, value)
    return number


def _as_integer(field: str, value: Any) -> int:
    number = _as_decimal(field, value)
    if number != number.to_integral_value():
        raise _invalid_filter_value(field, value)
    return int(number)


def _contains(field: str, value: str) -> ComparisonOperation:
    return ComparisonOperation(operator=FilterOperator.CONTAINS, field=field, value=value)


def _contains_all(field: str, values: list[str]) -> FilterOperation:
    if len(values) == 1:
        return _contains(field, values[0])
    return LogicalOperation(operator=FilterOperator.AND, operations=[_contains(field, value) for value in values])


def _contains_any(field: str, values: list[str]) -> ComparisonOperation:
    if len(values) == 1:
        return _contains(field, values[0])
    return ComparisonOperation(operator=FilterOperator.ELEM_MATCH, field=field, value={FilterOperator.IN.value: values})


def _negated(operation: FilterOperation) -> LogicalOperation:
    return LogicalOperation(operator=FilterOperator.NOT, operations=[operation])


_LIST_FILTER_OPERATORS = frozenset({FilterOperator.EQ, FilterOperator.CONTAINS, FilterOperator.IN, FilterOperator.NIN})


def _list_field_operation(operation: ComparisonOperation, name: str) -> FilterOperation:
    field, operator = operation.field, operation.operator
    if operator not in _LIST_FILTER_OPERATORS:
        raise _unsupported_filter_operator(field, operator)
    enum_type = _LIST_FILTER_FIELDS[name]
    values = [_as_list_value(field, enum_type, item) for item in _filter_values(field, operation.value)]
    if operator == FilterOperator.IN:
        return _contains_any(field, values)
    if operator != FilterOperator.NIN:
        return _contains_all(field, values)
    contains_none = _negated(_contains_any(field, values))
    if name in _LIST_FILTER_FIELDS_EMPTY_WHEN_MISSING:
        return contains_none
    is_missing = ComparisonOperation(operator=FilterOperator.EQ, field=field, value=None)
    return LogicalOperation(operator=FilterOperator.AND, operations=[_negated(is_missing), contains_none])


def _number_field_operation(operation: ComparisonOperation) -> FilterOperation:
    field, operator, value = operation.field, operation.operator, operation.value
    if operator in _INTEGER_BOUND_ROUNDING:
        bound = _as_decimal(field, value).to_integral_value(rounding=_INTEGER_BOUND_ROUNDING[operator])
        return operation.model_copy(update={"value": int(bound)})
    if operator == FilterOperator.EQ and isinstance(value, list):
        operator = FilterOperator.IN
    # The store compares $eq/$in/$nin as text, so the operand must render exactly as the stored integer.
    if operator in (FilterOperator.IN, FilterOperator.NIN):
        numbers = [_as_integer(field, item) for item in _filter_values(field, value)]
        return operation.model_copy(update={"operator": operator, "value": numbers})
    if operator == FilterOperator.EQ:
        return operation.model_copy(update={"value": _as_integer(field, value)})
    raise _unsupported_filter_operator(field, operator)


def _list_and_number_filter_values(operation: FilterOperation, names_by_entity_path: dict[str, str]) -> FilterOperation:
    """Validate list and number filter values, and match list fields by membership."""
    if isinstance(operation, ComparisonOperation):
        name = names_by_entity_path.get(operation.field, operation.field)
        if name in _LIST_FILTER_FIELDS:
            return _list_field_operation(operation, name)
        if operation.field in _METADATA_NUMBER_FILTER_FIELDS:
            return _number_field_operation(operation)
        return operation
    if isinstance(operation, LogicalOperation):
        return operation.model_copy(
            update={
                "operations": [
                    _list_and_number_filter_values(child, names_by_entity_path) for child in operation.operations
                ]
            }
        )
    return operation


# Filter classes for Model Entity queries
class ModelEntityFilter(Filter):
    """Filter for Model Entity queries."""

    model_config = ConfigDict(regex_engine="python-re")

    name: StringFilter | str | None = Field(None, description="Filter by name.")
    project: Optional[str] = Field(None, description="Filter by project name.")
    workspace: Optional[str] = Field(None, description="Filter by workspace id.")
    base_model: Optional[Union[bool, str]] = Field(
        default=None,
        description="Filter by base model: true = has a base model, false = no base model, "
        "string = match base model name.",
    )
    adapters: Annotated[Optional[bool], map_entity_field("adapters")] = Field(
        default=None,
        description="Filter by Parameter Efficient Fine-tuning adapters: true = has at least one adapter, "
        "false = has none.",
    )
    finetuning_type: Optional[Union[FinetuningType, bool]] = Field(
        None, description="Filter models that have been perviously finetuned."
    )
    prompt: Optional[bool] = Field(default=None, description="Filter models with prompt engineering data.")
    lora_enabled: Optional[bool] = Field(
        default=None,
        description="Filter models by whether their deployment config has LoRA enabled.",
    )
    description: StringFilter | str | None = Field(None, description="Filter by description.")
    fileset: Optional[Union[bool, FilesetRefStr]] = Field(
        None,
        description="Filter by fileset: true = has a fileset, false = no fileset, "
        f"string = match a fileset reference. {FILESET_REF_PATTERN_DESCRIPTION}",
    )
    family: Annotated[StringFilter | str | None, map_entity_field("data.spec.family")] = Field(
        default=None,
        description="Filter by model architecture family (e.g. 'llama', 'mixtral').",
    )
    model_providers: Annotated[str | list[str] | None, map_entity_field("data.model_providers")] = Field(
        default=None,
        description=(
            "Filter models served by a ModelProvider, in the form {workspace}/{provider_name}. "
            "A name without a workspace is looked up in the workspace being listed. "
            "A list matches models served by all of them; use $in for any and $nin for none, "
            "e.g. filter[model_providers][$in]=default/a&filter[model_providers][$in]=default/b."
        ),
    )
    display_name: Annotated[StringFilter | str | None, map_entity_field("data.metadata.display_name")] = Field(
        default=None, description="Filter by the display name in the model's metadata."
    )
    capabilities: Annotated[
        ModelCapability | list[ModelCapability] | None, map_entity_field("data.metadata.capabilities")
    ] = Field(
        default=None,
        description="Filter models whose metadata lists this capability, e.g. 'tool_calling'. "
        "A list matches models with all of them; use $in for any and $nin for none.",
    )
    input_modalities: Annotated[
        ModelModality | list[ModelModality] | None, map_entity_field("data.metadata.input_modalities")
    ] = Field(
        default=None,
        description="Filter models whose metadata says they accept this modality, e.g. 'image'. "
        "A list matches models that accept all of them; use $in for any and $nin for none.",
    )
    output_modalities: Annotated[
        ModelModality | list[ModelModality] | None, map_entity_field("data.metadata.output_modalities")
    ] = Field(
        default=None,
        description="Filter models whose metadata says they produce this modality. "
        "A list matches models that produce all of them; use $in for any and $nin for none.",
    )
    context_length: Annotated[NumberFilter | int | None, map_entity_field("data.metadata.context_length")] = Field(
        default=None, description="Filter by context window in tokens, e.g. filter[context_length][$gte]=128000."
    )
    max_output_tokens: Annotated[NumberFilter | int | None, map_entity_field("data.metadata.max_output_tokens")] = (
        Field(default=None, description="Filter by maximum output tokens, e.g. filter[max_output_tokens][$gte]=8192.")
    )
    parameter_count: Annotated[NumberFilter | int | None, map_entity_field("data.metadata.parameter_count")] = Field(
        default=None, description="Filter by total parameter count, e.g. filter[parameter_count][$lte]=10000000000."
    )
    created_at: Optional[DatetimeFilter] = Field(None, description="Filter entities based on creation date.")
    updated_at: Optional[DatetimeFilter] = Field(None, description="Filter entities based on update date.")

    @classmethod
    def translate_operation(cls, operation: FilterOperation) -> FilterOperation:
        names_by_entity_path = {path: name for name, path in cls._get_entity_field_map().items()}
        return super().translate_operation(
            _list_and_number_filter_values(_adapters_as_exists(operation), names_by_entity_path)
        )


class AdapterEntityFilter(Filter):
    """Filter for Adapter list queries."""

    model_config = ConfigDict(regex_engine="python-re")

    name: StringFilter | str | None = Field(None, description="Filter by adapter name.")
    model: Annotated[StringFilter | str | None, map_entity_field("data.model")] = Field(
        default=None,
        description="Filter by parent (base) model entity reference in the form {workspace}/{model_name}.",
    )
    description: StringFilter | str | None = Field(None, description="Filter by description.")
    fileset: Optional[str] = fileset_ref_field(
        None,
        "Filter by fileset reference.",
    )
    finetuning_type: Optional[FinetuningType] = Field(None, description="Filter by fine-tuning / PEFT type.")
    enabled: Optional[bool] = Field(
        None, description="Filter by whether the adapter is enabled for inference after training."
    )
    created_at: Optional[DatetimeFilter] = Field(None, description="Filter entities based on creation date.")
    updated_at: Optional[DatetimeFilter] = Field(None, description="Filter entities based on update date.")


# ============================================================================
# ModelDeploymentConfig and ModelDeployment Schemas
# ============================================================================


class ModelType(str, Enum):
    """Model type enum for NIM deployments."""

    LLM = "llm"
    EMBED = "embed"
    OTHER = "other"


class K8sNIMOperatorConfig(BaseModel):
    """Kubernetes configuration for NIM deployment via k8s-nim-operator.

    These fields provide typed access to commonly-used NIMService Spec fields
    and are applied before override_config in the compilation precedence.
    """

    resources: Optional[Dict[str, Any]] = Field(
        default=None,
        description="Kubernetes resource requirements including requests and limits. "
        "Example: {'requests': {'cpu': '2', 'memory': '8Gi'}, 'limits': {'memory': '16Gi'}}",
    )
    tolerations: Optional[List[Dict[str, Any]]] = Field(
        default=None,
        description="Kubernetes tolerations for pod scheduling. "
        "Example: [{'key': 'nvidia.com/gpu', 'operator': 'Exists', 'effect': 'NoSchedule'}]",
    )
    node_selector: Optional[Dict[str, str]] = Field(
        default=None,
        description="Kubernetes node selector for pod placement. "
        "Example: {'node-type': 'gpu-node', 'zone': 'us-west1-a'}",
    )
    startup_probe_grace_seconds: Optional[int] = Field(
        default=None,
        description="Grace period in seconds for NIM startup. "
        "Determines how long Kubernetes will wait for the NIM to become ready before restarting it. "
        "Example: 600 (10 minutes). "
        "Must be a positive integer.",
        gt=0,
    )


class Engine(str, Enum):
    """Inference engine selecting the compiler path for a deployment.

    The engine determines what command, image, and env a deployment compiles to.
    The fields a compiler consumes are not engine-specific; engines take the same
    inputs (model_spec + executor_config) and differ in what they do with them.
    """

    NIM = "nim"
    VLLM = "vllm"
    # Plain container: run image + args + env, no inference-engine compiler.
    GENERIC = "generic"


class ModelDeploymentConfigModelSpec(BaseModel):
    """What model to serve and how -- independent of the executor it runs on.

    Executor-invariant facts about the model. The compiler resolves the weight
    source per engine; serving fields override the model entity spec when set.
    """

    model_type: Optional[ModelType] = Field(default=None, description="Type of model being deployed")

    # Model source configuration (the compiler resolves these per engine)
    model_namespace: Optional[str] = Field(
        default=None,
        description="Model repository namespace - organization/user namespace as it exists in repo_id.",
        max_length=constants.MAX_LENGTH_255,
    )
    model_name: Optional[str] = Field(
        default=None,
        description="Model name - model repository name for model weights.",
        max_length=constants.MAX_LENGTH_255,
    )
    model_revision: Optional[str] = Field(
        default=None,
        description="Model revision (branch, tag, or commit). If not specified, parsed from model_name @revision suffix or defaults to 'main'",
        max_length=constants.MAX_LENGTH_255,
    )

    # Serving configuration (overrides model entity spec if set)
    chat_template: Optional[str] = Field(
        default=None,
        description="Jinja2 chat template string for the model. Overrides the chat_template from ModelEntity.spec "
        "if both are set. Used by the engine to format chat completions.",
    )
    tool_call_config: Optional[ToolCallConfig] = Field(
        default=None,
        description="Tool calling configuration for the deployment. Overrides tool_call_config from "
        "ModelEntity.spec if both are set. Controls how the model handles function/tool calling.",
    )

    # LoRA -- drives the adapter sidecar wiring (see LoRA Hot-Reload)
    lora_enabled: bool = Field(default=False, description="Whether to enable LoRA support")


class ContainerExecutorConfig(BaseModel):
    """Compute + container settings shared by the docker and k8s executors.

    Both the docker and k8s executors run containers and share this shape.
    A future non-container executor (e.g. subprocess) would warrant turning
    ``executor_config`` into a discriminated union.
    """

    gpu: int = Field(description="Number of GPUs required for the deployment. 0 = CPU-only.", ge=0)
    disk_size: str = Field(default="50Gi", description="Disk size for the deployment")

    # Image -- None falls back to the engine's configured default
    # (e.g. default_vllm_image / default_nimservice_image). Required for
    # engine="generic" (no platform default exists).
    image_name: Optional[str] = Field(
        default=None,
        description="Container image name. If not specified, defaults to the engine's configured image "
        "(e.g. default_vllm_image / default_nimservice_image). Required for engine='generic'.",
        max_length=constants.MAX_LENGTH_255,
    )
    image_tag: Optional[str] = Field(
        default=None,
        description="Container image tag. If not specified, defaults to the engine's configured image tag.",
        max_length=constants.MAX_LENGTH_255,
    )

    # Readiness probe -- None falls back to the engine's default health path
    # (NIM: /v1/health/ready, vLLM: /health). Required for engine="generic"
    # (no engine default exists for an arbitrary container).
    health_check_path: Optional[str] = Field(
        default=None,
        description="HTTP path used for the container readiness probe. If not specified, defaults to the "
        "engine's standard health endpoint (e.g. '/v1/health/ready' for NIM, '/health' for vLLM). "
        "Set this for engine='generic' containers that expose a non-standard health endpoint.",
        max_length=constants.MAX_LENGTH_255,
    )

    # Pod securityContext user override (k8s backend only). When unset, the engine
    # picks an appropriate default (vLLM pins its image's user; generic runs as the
    # image's own user). Set these to run an arbitrary container as a specific
    # uid/gid -- e.g. a generic image that requires a particular user. Ignored by
    # the docker backend, which does not set a container user.
    run_as_user: Optional[int] = Field(
        default=None,
        ge=0,
        description="Pod securityContext runAsUser (uid) for the serving container (k8s backend only). "
        "If unset, the engine default applies (vLLM pins its image's user; generic uses the image's "
        "own user). Ignored by the docker backend.",
    )
    run_as_group: Optional[int] = Field(
        default=None,
        ge=0,
        description="Pod securityContext runAsGroup (gid) for the serving container (k8s backend only). "
        "If unset, the engine default applies. Ignored by the docker backend.",
    )

    # Escape hatches -- for anything not surfaced as a first-class field above
    additional_envs: Optional[Dict[str, str]] = Field(
        default=None, description="Additional environment variables for the deployment"
    )
    additional_args: list[str] = Field(
        default_factory=list,
        description="Raw container/`serve` args appended verbatim to the container's arg vector.",
    )

    # Kubernetes configuration for k8s-nim-operator (NIM engine on k8s only).
    # Carried here so the k8s NIM operator backend keeps working; ignored by the
    # docker and vLLM paths.
    k8s_nim_operator_config: Optional[K8sNIMOperatorConfig] = Field(
        default=None,
        description="Typed Kubernetes configuration for common NIMService Spec fields (NIM engine on k8s). "
        "Applied after defaults but before override_config. Ignored by non-NIM engines.",
    )

    # Raw per-container override map (NIM engine on k8s only).
    override_config: Optional[Dict[str, Any]] = Field(
        default=None,
        description="Partial NIMService Spec fragments deep-merged after generated defaults and "
        "k8s_nim_operator_config (NIM engine on k8s only). Supported keys: image, command, args, "
        "resources, env, readinessProbe, livenessProbe, startupProbe, nodeSelector, tolerations, "
        "userID, groupID, labels, initContainers, sidecarContainers. Unsupported keys are rejected "
        "at compile time. Ignored by non-NIM engines and docker runtime. One key is a platform "
        "directive rather than a Spec fragment and is honored on both runtimes: nimLegacy (default "
        "true) emits the legacy NIM_MODEL_NAME / NIM_MODEL_PATH weight env vars; set it false for "
        "images that retired those names and expect NIM_ENGINE_MODEL_NAME / NIM_ENGINE_MODEL_PATH, "
        "since such images fail config validation when a retired name is set.",
    )


class ModelDeploymentStatus(str, Enum):
    """Status enum for ModelDeployment objects."""

    UNKNOWN = "UNKNOWN"  # Terminal
    CREATED = "CREATED"
    PENDING = "PENDING"
    READY = "READY"
    ERROR = "ERROR"  # Terminal
    DELETING = "DELETING"
    DELETED = "DELETED"  # Terminal
    LOST = "LOST"  # Terminal


class ModelDeploymentStatusHistoryItem(BaseModel):
    """Record of a status change in ModelDeployment history."""

    timestamp: datetime = Field(description="When this status was recorded")
    status: ModelDeploymentStatus = Field(description="The status at this point in time")
    status_message: str = Field(default="", description="Status message", max_length=1000)


class ModelDeploymentConfig(ModelEntityBaseModel):
    """
    ModelDeploymentConfig stores the configuration details for deploying a model.
    These objects are immutable with automatic versioning.

    The unique identifier is the combination of workspace/name/entity_version.
    """

    id: str = Field(
        default_factory=lambda: get_model_id("deploymentconfig"),
        description="Unique identifier for the deployment config",
    )
    entity_version: int = Field(
        description="Version of this deployment config. Automatically managed.",
    )
    description: Optional[str] = Field(
        default=None,
        description="Optional description of the deployment configuration",
        max_length=1000,
    )
    engine: Engine = Field(description="Inference engine selecting the compiler path (nim/vllm/generic)")
    model_spec: ModelDeploymentConfigModelSpec = Field(
        description="What model to serve and how -- independent of the executor it runs on"
    )
    executor_config: ContainerExecutorConfig = Field(
        description="Compute + container settings for the executor the deployment runs on"
    )
    model_entity_id: Optional[str] = Field(
        default=None,
        description="Optional reference to the base model entity ID for this deployment",
        max_length=constants.MAX_LENGTH_255,
    )


class ModelDeployment(ModelEntityBaseModel):
    """
    ModelDeployment represents a deployed instance of a model with a specific configuration.
    These objects are immutable with automatic versioning, except for status updates.

    The unique identifier is the combination of workspace/name/entity_version.
    """

    id: str = Field(
        default_factory=lambda: get_model_id("deployment"), description="Unique identifier for the deployment"
    )
    entity_version: int = Field(
        description="Version of this deployment. Automatically managed.",
    )
    config: str = Field(
        description="Reference to the ModelDeploymentConfig name",
        max_length=constants.MAX_LENGTH_255,
    )
    config_version: int = Field(
        description="Reference to the specific ModelDeploymentConfig version",
    )
    status: ModelDeploymentStatus = Field(
        default=ModelDeploymentStatus.UNKNOWN,
        description="Current status of the deployment, populated by models controller",
    )
    status_message: str = Field(
        default="",
        description="Detailed status message, populated by models controller",
        max_length=1000,
    )
    status_history: List[ModelDeploymentStatusHistoryItem] = Field(
        default_factory=list,
        description="History of status changes, ordered chronologically (oldest first)",
    )
    model_provider_id: Optional[str] = Field(
        default=None,
        description="Optional reference to the auto-created ModelProvider workspace/name (format: workspace/name)",
        max_length=constants.MAX_LENGTH_255,
    )
    model_provider_uid: str | None = Field(
        default=None, min_length=1, max_length=255, description="Immutable ID of the deployment provider."
    )
    auth_context: Optional[AuthContext] = Field(
        default=None, description="Auth context captured at deployment creation. "
    )


# ============================================================================
# Request/Response Models for ModelDeploymentConfig
# ============================================================================


class CreateModelDeploymentConfigRequest(BaseModel):
    """Request model for creating a ModelDeploymentConfig."""

    model_config = ConfigDict(
        regex_engine="python-re",
        extra="forbid",
        json_schema_extra={
            "examples": [
                {
                    "name": "nim-config-v1",
                    "engine": "nim",
                    "model_spec": {},
                    "executor_config": {"gpu": 1},
                }
            ]
        },
    )

    name: str = Field(
        description=f"Name of the deployment configuration. {constants.NAME_PATTERN_DESCRIPTION}",
        max_length=constants.NAME_MAX_LENGTH,
        pattern=constants.NAME_PATTERN,
        examples=["nim-config-v1", "production-config"],
    )
    project: Optional[str] = Field(
        default=None,
        description="The URN of the project associated with this deployment configuration",
        max_length=constants.MAX_LENGTH_255,
        pattern=constants.REGEX_WORD_CHARACTER_DOT_DASH_SLASH,
    )
    description: Optional[str] = Field(
        default=None,
        description="Optional description of the deployment configuration",
        max_length=1000,
    )
    engine: Engine = Field(description="Inference engine selecting the compiler path (nim/vllm/generic)")
    model_spec: ModelDeploymentConfigModelSpec = Field(
        description="What model to serve and how -- independent of the executor it runs on"
    )
    executor_config: ContainerExecutorConfig = Field(
        description="Compute + container settings for the executor the deployment runs on"
    )
    model_entity_id: Optional[str] = Field(
        default=None,
        description="Optional reference to the base model entity ID for this deployment",
        max_length=constants.MAX_LENGTH_255,
    )


class UpdateModelDeploymentConfigRequest(BaseModel):
    """Request model for updating a ModelDeploymentConfig (creates new version)."""

    model_config = ConfigDict(
        regex_engine="python-re",
        extra="forbid",
        json_schema_extra={
            "examples": [
                {
                    "engine": "nim",
                    "model_spec": {},
                    "executor_config": {"gpu": 1},
                }
            ]
        },
    )

    description: Optional[str] = Field(
        default=None,
        description="Optional description of the deployment configuration",
        max_length=1000,
    )
    engine: Engine = Field(description="Inference engine selecting the compiler path (nim/vllm/generic)")
    model_spec: ModelDeploymentConfigModelSpec = Field(
        description="What model to serve and how -- independent of the executor it runs on"
    )
    executor_config: ContainerExecutorConfig = Field(
        description="Compute + container settings for the executor the deployment runs on"
    )
    model_entity_id: Optional[str] = Field(
        default=None,
        description="Optional reference to the base model entity ID for this deployment",
        max_length=constants.MAX_LENGTH_255,
    )


class ListModelDeploymentConfigsRequest(BaseModel):
    """Request model for listing ModelDeploymentConfigs."""

    workspace: Optional[str] = Field(
        default=None,
        description=f"Optional workspace to filter deployment configs. {constants.REGEX_WORD_CHARACTER_DOT_DASH_DESCRIPTION}",
        max_length=constants.MAX_LENGTH_255,
        pattern=constants.REGEX_WORD_CHARACTER_DOT_DASH,
    )
    project: Optional[str] = Field(
        default=None,
        description="Optional project URN to filter deployment configs",
        max_length=constants.MAX_LENGTH_255,
        pattern=constants.REGEX_WORD_CHARACTER_DOT_DASH_SLASH,
    )


# ============================================================================
# Request/Response Models for ModelDeployment
# ============================================================================


class CreateModelDeploymentRequest(BaseModel):
    """Request model for creating a ModelDeployment."""

    model_config = REQUEST_CONFIG

    name: str = Field(
        description=f"Name of the deployment. {constants.NAME_PATTERN_DESCRIPTION}",
        max_length=constants.NAME_MAX_LENGTH,
        pattern=constants.NAME_PATTERN,
        examples=["llama-deploy-v1", "production-nim"],
    )
    project: Optional[str] = Field(
        default=None,
        description="The URN of the project associated with this deployment",
        max_length=constants.MAX_LENGTH_255,
        pattern=constants.REGEX_WORD_CHARACTER_DOT_DASH_SLASH,
    )
    config: str = Field(
        description="Reference to the ModelDeploymentConfig name",
        max_length=constants.MAX_LENGTH_255,
    )
    config_version: Optional[int] = Field(
        default=None,
        description="Reference to a specific ModelDeploymentConfig version. If not specified, uses latest.",
    )


class UpdateModelDeploymentRequest(BaseModel):
    """Request model for updating a ModelDeployment (creates new version)."""

    model_config = REQUEST_CONFIG

    config: str = Field(
        description="Reference to the ModelDeploymentConfig name",
        max_length=constants.MAX_LENGTH_255,
    )
    config_version: Optional[int] = Field(
        default=None,
        description="Reference to a specific ModelDeploymentConfig version. If not specified, uses latest.",
    )


class UpdateModelDeploymentStatusRequest(BaseModel):
    """Request model for updating ModelDeployment status."""

    model_config = REQUEST_CONFIG

    status: ModelDeploymentStatus = Field(description="New status for the deployment")
    status_message: str = Field(default="", description="Detailed status message", max_length=1000)
    model_provider_id: Optional[str] = Field(
        default=None,
        description="Optional reference to the auto-created ModelProvider workspace/name (format: workspace/name)",
        max_length=constants.MAX_LENGTH_255,
    )
    model_provider_uid: str | None = Field(
        default=None, min_length=1, max_length=255, description="Immutable ID of the deployment provider."
    )


class ListModelDeploymentsRequest(BaseModel):
    """Request model for listing ModelDeployments."""

    workspace: Optional[str] = Field(
        default=None,
        description=f"Optional workspace to filter deployments. {constants.REGEX_WORD_CHARACTER_DOT_DASH_DESCRIPTION}",
        max_length=constants.MAX_LENGTH_255,
        pattern=constants.REGEX_WORD_CHARACTER_DOT_DASH,
    )
    project: Optional[str] = Field(
        default=None,
        description="Optional project URN to filter deployments",
        max_length=constants.MAX_LENGTH_255,
        pattern=constants.REGEX_WORD_CHARACTER_DOT_DASH_SLASH,
    )
    status: Optional[ModelDeploymentStatus] = Field(default=None, description="Optional status to filter deployments")
    all_versions: bool = Field(
        default=False,
        description="If False (default), return only the latest version of each deployment. "
        "If True, return all versions matching the filters.",
    )


# ============================================================================
# Filter and Search classes for Pagination Support
# ============================================================================


class PromptFilter(Filter):
    """Filter for Prompt queries."""

    workspace: Optional[str] = Field(None, description="Filter by workspace.")
    project: Optional[str] = Field(None, description="Filter by project URN.")
    name: Optional[str] = Field(None, description="Filter by name.")
    description: Optional[str] = Field(None, description="Filter by description.")
    created_at: Optional[DatetimeFilter] = Field(None, description="Filter by creation date.")
    updated_at: Optional[DatetimeFilter] = Field(None, description="Filter by update date.")


def _provider_host_filter(operation: FilterOperation) -> FilterOperation:
    """Match the effective host within its stored representation, before pagination."""
    if isinstance(operation, LogicalOperation):
        return operation.model_copy(update={"operations": [_provider_host_filter(op) for op in operation.operations]})
    if isinstance(operation, ComparisonOperation) and operation.field == "data.host_url":
        config_absent = ComparisonOperation(operator=FilterOperator.EQ, field="data.backend_config", value=None)
        config_present = LogicalOperation(operator=FilterOperator.NOT, operations=[config_absent])
        nested_host_match = operation.model_copy(update={"field": "data.backend_config.host_url"})
        legacy_match = LogicalOperation(operator=FilterOperator.AND, operations=[config_absent, operation])
        nested_match = LogicalOperation(operator=FilterOperator.AND, operations=[config_present, nested_host_match])
        return LogicalOperation(operator=FilterOperator.OR, operations=[legacy_match, nested_match])
    return operation


class ModelProviderFilter(Filter):
    """Filter for ModelProvider queries."""

    @classmethod
    def translate_operation(cls, operation: FilterOperation) -> FilterOperation:
        return _provider_host_filter(super().translate_operation(operation))

    workspace: Optional[str] = Field(None, description="Filter by workspace.")
    project: Optional[str] = Field(None, description="Filter by project URN.")
    status: Optional[ModelProviderStatus] = Field(None, description="Filter by status.")
    model_deployment_id: Optional[str] = Field(None, description="Filter by associated deployment ID.")
    name: StringFilter | str | None = Field(None, description="Filter by name.")
    description: StringFilter | str | None = Field(None, description="Filter by description.")
    host_url: StringFilter | str | None = Field(None, description="Filter by host URL.")
    created_at: Optional[DatetimeFilter] = Field(None, description="Filter by creation date.")
    updated_at: Optional[DatetimeFilter] = Field(None, description="Filter by update date.")


class ModelDeploymentConfigFilter(Filter):
    """Filter for ModelDeploymentConfig queries."""

    workspace: Optional[str] = Field(None, description="Filter by workspace.")
    project: Optional[str] = Field(None, description="Filter by project URN.")
    model_entity_id: Optional[str] = Field(None, description="Filter by associated model entity ID.")
    name: Annotated[StringFilter | str | None, map_entity_field("data.base_name")] = Field(
        None, description="Filter by config name."
    )
    description: StringFilter | str | None = Field(None, description="Filter by description.")
    created_at: Optional[DatetimeFilter] = Field(None, description="Filter by creation date.")
    updated_at: Optional[DatetimeFilter] = Field(None, description="Filter by update date.")


class ModelDeploymentFilter(Filter):
    """Filter for ModelDeployment queries."""

    workspace: Optional[str] = Field(None, description="Filter by workspace.")
    project: Optional[str] = Field(None, description="Filter by project URN.")
    status: Optional[ModelDeploymentStatus] = Field(None, description="Filter by status.")
    config: StringFilter | str | None = Field(None, description="Filter by config name.")
    model_provider_id: Optional[str] = Field(None, description="Filter by model provider ID.")
    name: Annotated[StringFilter | str | None, map_entity_field("data.base_name")] = Field(
        None, description="Filter by deployment name."
    )
    status_message: StringFilter | str | None = Field(None, description="Filter by status message.")
    created_at: Optional[DatetimeFilter] = Field(None, description="Filter by creation date.")
    updated_at: Optional[DatetimeFilter] = Field(None, description="Filter by update date.")
