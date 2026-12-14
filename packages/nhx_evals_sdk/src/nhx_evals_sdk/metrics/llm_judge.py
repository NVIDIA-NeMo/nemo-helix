# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""LLM judge metric runtime implementation."""

import asyncio
import json
import logging
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager, nullcontext
from copy import copy, deepcopy
from typing import Any, Literal, Protocol, Self

import nhx_evals_sdk.inference as inference
from nhx_evals_sdk.inference import InferenceFn, InferenceHookParams
from nhx_evals_sdk.inference import new_hooks as _new_inference_hooks
from nhx_evals_sdk.metrics.hooks import HooksBase
from nhx_evals_sdk.metrics.protocol import (
    MetricInput,
    MetricOutput,
    MetricOutputSpec,
    MetricResult,
)
from nhx_evals_sdk.metrics.resolution import JudgeModelMixin, resolve_model_refs
from nhx_evals_sdk.metrics.template_rendering import (
    TemplateSample,
    build_template_context,
    sample_template_payload,
)
from nhx_evals_sdk.resilience.policy import use_retry_backoff
from nhx_evals_sdk.resolver_protocols import ModelResolver, SecretResolver
from nhx_evals_sdk.structured_output import (
    InferenceStructuredOutput,
    StructuredOutputMode,
    deferred_probe,
    detect_structured_output_mode,
    pop_unresolved_format,
)
from nhx_evals_sdk.templates import render_request, renders_native_request
from nhx_evals_sdk.values.common import SupportedJobTypes
from nhx_evals_sdk.values.llm_judge_defaults import (
    default_judge_prompt_template_chat,
    default_judge_prompt_template_completions,
    default_judge_prompt_template_for_model,
)
from nhx_evals_sdk.values.metrics import LLM_JUDGE_SCORES_CONTEXT_KEY, LLMJudge
from nhx_evals_sdk.values.models import Model, ModelRef, completion_route
from nhx_evals_sdk.values.params import InferenceParams, ReasoningParams, RunConfig, RunConfigOnline
from nhx_evals_sdk.values.results import MetricScore
from nhx_evals_sdk.values.scores import (
    JSONScoreParser,
    RangeScore,
    RubricScore,
    Score,
    ScoreParser,
    ScoreParserJSON,
    ScoreParserRegex,
)
from openai import AsyncOpenAI
from pydantic import PrivateAttr
from pydantic_core import PydanticUndefined

__all__ = [
    "InferenceParams",
    "LLMJudgeMetric",
    "Model",
    "ModelRef",
    "ReasoningParams",
    "Score",
    "default_judge_prompt_template_chat",
    "default_judge_prompt_template_completions",
    "generate_structured_output",
    "new_hooks",
]

_logger = logging.getLogger(__name__)


@asynccontextmanager
async def _judge_deadline(phase: str, seconds: float) -> AsyncGenerator[None, None]:
    deadline = asyncio.timeout(seconds)
    try:
        async with deadline:
            yield
    except TimeoutError as error:
        if deadline.expired():
            raise TimeoutError(f"LLM judge {phase} exceeded its {seconds:g}s deadline") from error
        raise


class _LLMJudgeHookParams(InferenceHookParams, Protocol):
    model: Model | ModelRef
    scores: list[Score]
    prompt_template: str | dict | None


class LLMJudgeMetric(JudgeModelMixin, HooksBase, LLMJudge):
    """Runtime metric implementation for LLM-as-a-judge scoring."""

    _use_max_completion_tokens: bool = False
    _api_key: str | None = None
    _client: AsyncOpenAI | None = PrivateAttr(default=None)
    _direct_probe_cache: dict = PrivateAttr(default_factory=dict)
    _preflight_lock: asyncio.Lock | None = PrivateAttr(default=None)
    _inference_fn: InferenceFn | None = None
    _parsers: dict[str, ScoreParser] = PrivateAttr(default_factory=dict)
    _score_dumps: dict[str, dict[str, Any]] = PrivateAttr(default_factory=dict)
    _prompt_template_is_default: bool = PrivateAttr(default=False)
    job_type: Literal[SupportedJobTypes.ONLINE, SupportedJobTypes.OFFLINE] = SupportedJobTypes.ONLINE

    @property
    def client(self) -> AsyncOpenAI:
        """Lazily instantiates the client on first access."""
        if self._client is None:
            self._client = inference.new_inference_client(self._require_model(), api_key=self._api_key)
        return self._client

    def __setstate__(self, state: dict[str, Any]) -> None:
        """Restore field defaults omitted by older pickled judges."""
        super().__setstate__(state)
        self._direct_probe_cache = {}
        for name, field in type(self).model_fields.items():
            if name not in self.__dict__ and not field.is_required():
                self.__dict__[name] = field.get_default(call_default_factory=True, validated_data=self.__dict__)

    def __deepcopy__(self, memo: dict[int, Any] | None = None) -> Self:
        """
        Override Pydantic __deepcopy__ which returns a deep copy of the model with support to instantiate a new
        AsyncOpenAI client.
        """
        cls = type(self)
        m = cls.__new__(cls)
        object.__setattr__(m, "__dict__", deepcopy(self.__dict__, memo=memo))
        object.__setattr__(m, "__pydantic_extra__", deepcopy(self.__pydantic_extra__, memo=memo))
        # This next line doesn't need a deepcopy because __pydantic_fields_set__ is a set[str],
        # and attempting a deepcopy would be marginally slower.
        object.__setattr__(m, "__pydantic_fields_set__", copy(self.__pydantic_fields_set__))

        if not hasattr(self, "__pydantic_private__") or self.__pydantic_private__ is None:
            object.__setattr__(m, "__pydantic_private__", None)
        else:
            # Runtime auth/client state must be recreated for the copied model.
            private_attrs = deepcopy(
                {
                    k: v
                    for k, v in self.__pydantic_private__.items()
                    if v is not PydanticUndefined
                    and k not in {"_client", "_api_key", "_preflight_lock", "_direct_probe_cache"}
                },
                memo=memo,
            )
            private_attrs["_client"] = None
            private_attrs["_api_key"] = None
            private_attrs["_preflight_lock"] = None
            private_attrs["_direct_probe_cache"] = {}
            object.__setattr__(m, "__pydantic_private__", private_attrs)

        return m

    def set_inference_fn(self, inference_fn: InferenceFn) -> None:
        """Set the inference function to use for LLM calls."""
        self._direct_probe_cache = {}
        self._inference_fn = inference_fn

    def apply_evaluation_job_params(self, params: RunConfig) -> None:
        """Apply execution job type before resolving generated prompt defaults."""
        self.job_type = SupportedJobTypes.ONLINE if isinstance(params, RunConfigOnline) else SupportedJobTypes.OFFLINE
        self._ensure_default_prompt_template()

    def output_spec(self) -> list[MetricOutputSpec]:
        """Return outputs emitted by this metric."""
        specs: list[MetricOutputSpec] = []
        for score in self.scores:
            if isinstance(score, RubricScore):
                specs.append(MetricOutputSpec.continuous_score(score.name, description=score.description))
                specs.append(
                    MetricOutputSpec.label(
                        f"{score.name}.label",
                        description=f"Selected rubric label for {score.name}",
                    )
                )
            else:
                specs.append(MetricOutputSpec.continuous_score(score.name, description=score.description))
        return specs

    def _handle_none_output_error(self, response: dict) -> ValueError:
        error_message = "LLM judge returned no usable textual content for score parsing"
        message = response.get("choices", [{}])[0].get("message")
        if isinstance(message, dict):
            has_reasoning = any(
                isinstance(value, str) and bool(value.strip())
                for value in (message.get("reasoning"), message.get("reasoning_content"))
            )
            if has_reasoning:
                error_message = (
                    f"{error_message}. The response contains reasoning output but no final text content; "
                    "the `max_tokens` budget may have been used entirely by reasoning. "
                    "Try increasing inference `max_tokens` "
                    "or configuring `inference.extra_body.nvext.max_thinking_tokens` for NIM endpoints"
                )
        return ValueError(f"{error_message}. Response: {response}.")

    def _validate_output_text(self, output_text: str | None, response: dict) -> str:
        """Ensure the judge returned textual content that can be parsed."""
        if isinstance(output_text, str):
            return output_text
        raise self._handle_none_output_error(response)

    def _handle_invalid_output(self, error: Exception, fallback: MetricResult, message: str) -> MetricResult:
        if self.ignore_request_failure:
            _logger.warning("%s: %s", message, str(error))
            return fallback
        raise error

    def _nan_result(self) -> MetricResult:
        outputs: list[MetricOutput] = []
        for score in self.scores:
            outputs.extend(_score_outputs(score, float("nan"), ""))
        return MetricResult(outputs=outputs)

    async def resolve_models(self, model_resolver: ModelResolver) -> None:
        """Resolve judge model references before the metric is used for evaluation."""
        await resolve_model_refs(self, model_resolver)
        self._client = None
        self._direct_probe_cache = {}
        self._api_key = None
        # `_preflight_lock` is deliberately not reset: clearing it mid-run would split preflight
        # synchronisation and let an in-flight scorer send an unprobed request.
        self._ensure_default_prompt_template()
        preprocess_hooks, postprocess_hooks = new_hooks(self)
        self.with_hooks(preprocess=preprocess_hooks, postprocess=postprocess_hooks)

    async def resolve_secrets(self, secret_resolver: SecretResolver) -> None:
        """Resolve API key secret if configured and reinitialize AsyncOpenAI client. Must be called before using the metric."""
        model = self._require_model()
        if model.api_key_secret:
            secret_name = model.api_key_secret.root
            self._api_key = await secret_resolver.resolve_secret(model.api_key_secret)
            if not self._api_key:
                raise ValueError(f"Missing secret '{secret_name}' for API key authentication with LLM judge.")
            self._client = inference.new_inference_client(model, api_key=self._api_key)

    async def preflight(self) -> None:
        """Probe a known route up front, or defer until row-specific routing is available."""
        self._ensure_default_prompt_template()
        hook = self._structured_hook()
        if hook is not None and self.structured_output and not self._probe_needs_row():
            template = self.prompt_template
            await self._resolve_probe(hook, use_chat=isinstance(template, dict) and "messages" in template)

    def _structured_hook(self) -> InferenceStructuredOutput | None:
        return next((h for h in self._preprocess_hooks if isinstance(h, InferenceStructuredOutput)), None)

    def _probe_needs_row(self) -> bool:
        template = self.prompt_template
        routing_fields = {"model", "extra_headers", "extra_query", "messages", "prompt"}
        if isinstance(template, str) and renders_native_request(template):
            return True
        if isinstance(template, dict) and template.keys() & {"model", "extra_headers", "extra_query"}:
            return True
        for hook in self._preprocess_hooks:
            if type(hook) is inference.AddInferenceParameter:
                if hook.params.keys() & routing_fields:
                    return True
            elif type(hook) not in (inference.InjectSystemMessage, inference.LogHook, InferenceStructuredOutput):
                return True
        return False

    async def _resolve_probe(
        self, hook: InferenceStructuredOutput, *, use_chat: bool, request: dict | None = None
    ) -> None:
        model = self._require_model()
        was_resolved = hook.resolved
        lock = self._require_preflight_lock() if request is None else nullcontext()
        async with _judge_deadline("probe", self.probe_timeout_seconds), lock:
            if not was_resolved and hook.resolved:
                return  # A concurrent caller completed this probe.
            with use_retry_backoff(self.backoff_initial_ms, self.backoff_cap_ms):
                mode = await detect_structured_output_mode(
                    model=model,
                    inference_fn=self.inference_fn,
                    api_key=self._api_key,
                    max_retries=self.probe_max_retries,
                    use_chat=use_chat or completion_route(model.url) == "/chat/completions",
                    client=self.client,
                    request=request,
                    direct_cache=self._direct_probe_cache if request is not None else None,
                )
            hook.set_mode(mode)

    def _require_preflight_lock(self) -> asyncio.Lock:
        """Return this metric's preflight lock, created lazily to keep the metric deep-copyable."""
        if self._preflight_lock is None:
            self._preflight_lock = asyncio.Lock()
        return self._preflight_lock

    @staticmethod
    def _structured_output_needs_chat(hooks: list[inference.PreprocessRequest]) -> bool:
        """Whether a format hook needs the chat-only response_format parameter."""
        return any(
            isinstance(hook, InferenceStructuredOutput) and hook.mode == StructuredOutputMode.OPENAI_RESPONSE_FORMAT
            for hook in hooks
        )

    @property
    def inference_fn(self) -> InferenceFn:
        """Get the inference function, defaulting to the global one if not injected."""
        return self._inference_fn or inference.make_inference_request

    def model_post_init(self, context: Any, /) -> None:
        # Pydantic runs model_post_init() during BaseModel construction, before any
        # custom __init__ logic would execute. Derive structured_output here so the
        # first parser initialization validates against the finalized JSON schema.
        self._prompt_template_is_default = self.prompt_template is None
        self.structured_output = generate_structured_output(self)
        self._initialize_score_parsers()
        preprocess_hooks, postprocess_hooks = new_hooks(self)
        self.with_hooks(preprocess=preprocess_hooks, postprocess=postprocess_hooks)
        return super().model_post_init(context)

    def _ensure_default_prompt_template(self) -> None:
        """Set the default prompt template for the configured judge model."""
        if not self._prompt_template_is_default:
            return
        if isinstance(self.model, ModelRef):
            return
        self.prompt_template = default_judge_prompt_template_for_model(self.model, self.job_type)

    def _initialize_score_parsers(self) -> None:
        if not self.scores:
            return

        for score in self.scores:
            if not score.parser:
                raise ValueError(f"parser is required for LLM-as-a-Judge score {score.name}: {score}")

            parser_type = score.parser.type
            if parser_type == ScoreParserJSON.parser_type:
                parser = ScoreParserJSON(score=score, structured_output=self.structured_output)
            elif parser_type == ScoreParserRegex.parser_type:
                parser = ScoreParserRegex(score=score)
            else:
                raise ValueError(f"unknown parser type for LLM-as-a-Judge score {score.name}: {parser_type}")

            self._parsers[score.name] = parser
            self._score_dumps[score.name] = score.model_dump(mode="json", exclude={"parser"})

    def _render_request(self, item: dict, sample: TemplateSample) -> dict:
        return self._prepare_request(self._render_prompt(item, sample), self._preprocess_hooks)

    def _render_prompt(self, item: dict, sample: TemplateSample) -> dict:
        sample_payload = sample_template_payload(sample)
        overlapping_keys = set(item.keys()) & set(sample_payload.keys())
        if overlapping_keys:
            _logger.warning(
                "Dataset columns %s overlap with model response keys. "
                "Model response values will be used. "
                "To access your dataset values, use 'item.<column_name>' in your template.",
                overlapping_keys,
            )

        context = build_template_context(item, sample)
        if self._score_dumps:
            context[LLM_JUDGE_SCORES_CONTEXT_KEY] = self._score_dumps
        self._ensure_default_prompt_template()
        if self.prompt_template is None:
            model_ref = self.model.root if isinstance(self.model, ModelRef) else "<unknown>"
            raise ValueError(
                f"Model reference '{model_ref}' has not been resolved. "
                "Register it with LocalBackend.model_resolver.register_model() before local execution."
            )
        return render_request(self.prompt_template, context=context)

    def _prepare_request(self, request: dict, hooks: list[inference.PreprocessRequest]) -> dict:
        explicit_chat = completion_route(self._require_model().url) == "/chat/completions"
        if explicit_chat or self._structured_output_needs_chat(hooks):
            _promote_text_prompt(request)
        _serialize_message_contents(request)
        if "max_tokens" not in request and "max_completion_tokens" not in request:
            request["max_tokens"] = 1024

        request = inference.preprocess_request(request, hooks)
        if explicit_chat:
            _promote_text_prompt(request)  # A custom hook may have supplied a new prompt.
        if self._use_max_completion_tokens and "messages" in request and "max_tokens" in request:
            request.setdefault("max_completion_tokens", request.pop("max_tokens"))
        return request

    def _enable_max_completion_tokens(self) -> None:
        if not self._use_max_completion_tokens:
            _logger.warning(
                "Model does not support 'max_tokens' parameter. Switching to 'max_completion_tokens' for all future requests."
            )
            self._use_max_completion_tokens = True

    async def _request_score(self, request: dict) -> dict:
        return await inference.infer_with_token_fallback(
            lambda: self.inference_fn(self._require_model(), request, self.scoring_max_retries, client=self.client),
            request,
            self._enable_max_completion_tokens,
        )

    async def compute_scores(self, input: MetricInput) -> MetricResult:
        """Compute structured score output for one item/sample pair."""
        request = self._render_prompt(input.row.data, input.candidate)
        hooks = self._preprocess_hooks
        row_format = None
        hook = self._structured_hook()
        if hook is not None and not hook.resolved:
            if self._probe_needs_row():
                hooks = list(hooks)
                row_format = pop_unresolved_format(hooks)
            else:
                with deferred_probe():
                    await self.preflight()
        request = self._prepare_request(request, hooks)
        if row_format is not None:
            with deferred_probe():
                await self._resolve_probe(row_format, use_chat="messages" in request, request=request)
            request = row_format.preprocess(request)

        try:
            async with _judge_deadline("scoring", self.scoring_timeout_seconds):
                with use_retry_backoff(self.backoff_initial_ms, self.backoff_cap_ms):
                    response = await self._request_score(request)
        except (inference.ClientInferenceError, TimeoutError) as error:
            return self._handle_invalid_output(
                error, self._nan_result(), "Inference failed with LLM judge, marking as NaN"
            )

        try:
            output_text = self._validate_output_text(
                inference.process_output(response, hooks=self._postprocess_hooks),
                response,
            )
        except ValueError as error:
            return self._handle_invalid_output(
                error,
                self._nan_result(),
                "LLM judge returned invalid output, marking as NaN",
            )

        result = MetricResult(outputs=[])
        for score_name, parser in self._parsers.items():
            score = parser.parse(output_text)
            _logger.debug("Parsed score %s: %s", score_name, score.value)
            result.outputs.extend(_score_outputs(parser.score, score.value, _selected_rubric_label(score)))
        return result


def _promote_text_prompt(request: dict) -> None:
    if "prompt" in request and "messages" not in request:
        request["messages"] = [{"role": "user", "content": request.pop("prompt")}]


def _serialize_message_contents(request: dict) -> None:
    """JSON-encode chat message contents that a bare-expression template rendered as native values.

    ``{{ item }}`` keeps the row as a dict, which chat endpoints reject. Lists of typed content parts
    are valid chat content and are left alone.
    """
    for message in request.get("messages") or []:
        if not isinstance(message, dict):
            continue
        content = message.get("content")
        if content is None or isinstance(content, str) or _is_content_parts(content):
            continue
        message["content"] = json.dumps(content, default=str)


_CHAT_CONTENT_PART_TYPES = frozenset({"text", "image_url", "input_audio", "file", "video_url", "audio_url"})


def _is_content_parts(value: Any) -> bool:
    return isinstance(value, list) and all(
        isinstance(part, dict) and part.get("type") in _CHAT_CONTENT_PART_TYPES for part in value
    )


def _score_outputs(score: Score, value: float, label: str) -> list[MetricOutput]:
    outputs = [MetricOutput(name=score.name, value=value)]
    if isinstance(score, RubricScore):
        outputs.append(MetricOutput(name=f"{score.name}.label", value=label))
    return outputs


def _selected_rubric_label(score: MetricScore) -> str:
    """Return the selected rubric label recorded by the parser, or ``""`` when none was selected."""
    rubric_distribution = score.stats.rubric_distribution if score.stats else None
    for rubric_stat in rubric_distribution or []:
        if rubric_stat.count:
            return rubric_stat.label
    return ""


def new_hooks(params: _LLMJudgeHookParams | None):
    """Initialize preprocess and postprocess hooks for the LLM judge."""
    return _new_inference_hooks(params)


def generate_structured_output(params: _LLMJudgeHookParams) -> dict | None:
    """Derive JSON schema for LLM structured output from score criteria."""
    if params.structured_output:
        return params.structured_output

    properties: dict[str, dict[str, Any]] = {}
    for score in params.scores:
        if not isinstance(score.parser, JSONScoreParser):
            continue

        key = score.parser.json_path
        if isinstance(score, RubricScore):
            schema = {
                "type": "string",
                "enum": [rubric.label for rubric in score.rubric],
            }
        elif isinstance(score, RangeScore):
            schema = {
                "type": "integer" if score.is_integer else "number",
                "minimum": score.minimum,
                "maximum": score.maximum,
            }
        else:
            continue

        existing = properties.get(key)
        if existing is not None and existing != schema:
            raise ValueError(
                f"conflicting auto-generated structured_output for json_path '{key}'; "
                "provide explicit structured_output"
            )
        properties[key] = schema

    if not properties:
        return None

    return {
        "schema": {
            "type": "object",
            "properties": properties,
            "required": list(properties.keys()),
        }
    }
