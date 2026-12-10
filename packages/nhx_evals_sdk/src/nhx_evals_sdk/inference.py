# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import logging
from abc import ABC, abstractmethod
from collections.abc import Awaitable, Iterable
from contextvars import ContextVar
from typing import Any, Dict, Optional, Protocol, runtime_checkable
from urllib.parse import quote, urlparse, urlunparse

import httpx
import openai
from openai import AsyncOpenAI
from openai.types import Completion
from openai.types.chat import ChatCompletion
from pydantic import BaseModel, PrivateAttr

from nhx_evals_sdk.constants import PLACEHOLDER_INFERENCE_API_KEY
from nhx_evals_sdk.enums import ModelFormat
from nhx_evals_sdk.logging_utils import escape_log_value
from nhx_evals_sdk.metrics.redaction import (
    describe_error,
    redact_url_queries,
    redact_url_queries_in_http_logs,
    safe_error,
)
from nhx_evals_sdk.resilience.api import run_with_resilience
from nhx_evals_sdk.resilience.classifier import endpoint_identity
from nhx_evals_sdk.resilience.scheduler import ResilienceCancelledError
from nhx_evals_sdk.values import Model, ReasoningParams
from nhx_evals_sdk.values.models import filter_auth_headers
from nhx_evals_sdk.values.params import InferenceParams

# We use a context variable to store the requests log for the current request.
requests_log_var = ContextVar("requests_log")

#: Collects the calls a metric makes to set itself up while it scores a row, such as the probes
#: that detect structured-output support. They are not that row's scoring calls, so they stay out
#: of ``requests_log_var``. A job sets this to count their tokens once; unset, they are not kept.
setup_requests_log_var: ContextVar[list[dict[str, Any]]] = ContextVar("setup_requests_log")

#: Every row request log started while it is set, so a job can count the calls that completed
#: when a run raises before it returns its rows.
row_request_logs_var: ContextVar[list[list[dict[str, Any]]]] = ContextVar("row_request_logs")


def start_row_requests_log() -> list[dict[str, Any]]:
    """Start the request log for one row's generation or scoring and make it the current log."""
    row_requests: list[dict[str, Any]] = []
    requests_log_var.set(row_requests)
    started = row_request_logs_var.get(None)
    if started is not None:
        started.append(row_requests)
    return row_requests


#: Carries why a logged call failed. A failed call's entry has no response.
REQUEST_ERROR_KEY = "error"


def failed_request_log(request: object, error: BaseException, *, urls: Iterable[str] = ()) -> dict[str, Any]:
    """The request-log entry for a call that failed: what was asked, and why it got no response.

    The entry is saved with the row, so the error is described without URL query strings. ``urls``
    are the URLs the call went to; their query strings are removed exactly, also when the
    provider echoes them in its error body.
    """
    return {"request": request, "response": None, REQUEST_ERROR_KEY: describe_error(error, urls=urls)}


# We use a context variable for the name of the logger to use
logger_var = ContextVar("logger_name")


def get_logger() -> logging.Logger:
    return logging.getLogger(logger_var.get(__name__))


def merge_default_headers(model: Model, default_headers: dict | None) -> dict[str, str] | None:
    """Merge model-level and per-call default headers for one inference request."""
    if model.default_headers is None and default_headers is None:
        return None

    return {
        **(model.default_headers or {}),
        **(default_headers or {}),
    }


def redact_request_for_logging(request_body: dict[str, Any]) -> dict[str, Any]:
    """Return a copy of the request payload that is safe to persist in request logs."""
    redacted_request = dict(request_body)
    if "extra_headers" in redacted_request:
        filtered_headers = filter_auth_headers(redacted_request["extra_headers"])
        if filtered_headers:
            redacted_request["extra_headers"] = filtered_headers
        else:
            redacted_request.pop("extra_headers")
    # The model URL's query string travels as `extra_query`. A signed URL keeps its credential
    # there, so the outbound request carries it and the logged copy does not.
    redacted_request.pop("extra_query", None)
    return redacted_request


class StreamingNotSupportedError(ValueError):
    """The inference server returned a stream, which ``make_inference_request`` can't log or return."""


class ClientInferenceError(RuntimeError):
    def __init__(self, e: openai.APIStatusError, context: str | None = None):
        self.status_code: int = e.status_code
        error_detail = getattr(e.response, "text", str(e))
        # Build the base message
        message = f"Unable to complete inference because a {e.status_code} error occurred."
        # Add context if provided
        if context:
            message = f"{message} {context}"
        # Add details only if there's actual content
        if error_detail and error_detail.strip():
            message = f"{message} Details: {error_detail}"
        super().__init__(message)

    def with_message(self, message: str) -> "ClientInferenceError":
        """Return the same kind of error with another message and the same status code.

        Callers branch on this type and its status, so a message made safe to log keeps both.
        """
        replacement = ClientInferenceError.__new__(ClientInferenceError)
        RuntimeError.__init__(replacement, message)
        replacement.status_code = self.status_code
        return replacement


@runtime_checkable
class InferenceFn(Protocol):
    """Callable protocol for inference function dependency injection."""

    def __call__(
        self,
        model: Model,
        request: dict,
        max_retries: int | None,
        *,
        client: AsyncOpenAI | None = None,
        api_key: str | None = None,
        default_headers: dict | None = None,
        timeout: float | None = None,
    ) -> Awaitable[dict]: ...


class InferenceHookParams(Protocol):
    """Fields that new_hooks() actually reads from its params argument."""

    @property
    def system_prompt(self) -> str | None: ...

    @property
    def inference(self) -> InferenceParams | None: ...

    @property
    def structured_output(self) -> dict | None: ...

    @property
    def reasoning(self) -> ReasoningParams | None: ...


class InferenceMetricBase(BaseModel):
    """Reusable inference transport state for V2 metrics."""

    _inference_fn: InferenceFn | None = PrivateAttr(default=None)

    @property
    def inference_fn(self) -> InferenceFn:
        """Return the effective inference function for this metric."""
        return self._inference_fn or make_inference_request

    def set_inference_fn(self, inference_fn: InferenceFn) -> None:
        """Inject the inference function to use for this metric."""
        self._inference_fn = inference_fn


class PreprocessRequest(ABC):
    """Interface for preprocessing inference request."""

    @abstractmethod
    def preprocess(self, request: Dict, id: Optional[str] = None) -> Dict:
        pass


class PostprocessResponse(ABC):
    """Interface for postprocessing inference response."""

    @abstractmethod
    def postprocess(self, response: Dict, id: Optional[str] = None) -> Dict:
        pass


class LogHook(PreprocessRequest, PostprocessResponse):
    """
    Log the inference request and response
    """

    def __init__(self, logger: logging.Logger | None = None):
        self.logger = logger or logging.getLogger(__name__)

    def preprocess(self, request: Dict, id: Optional[str] = None) -> Dict:
        if id:
            self.logger.debug("Request %s: %s", id, request)
        else:
            self.logger.debug("Request: %s", request)
        return request

    def postprocess(self, response: Dict, id: Optional[str] = None) -> Dict:
        if id:
            self.logger.debug("Response %s: %s", id, response)
        else:
            self.logger.debug("Response: %s", response)
        return response


class AddInferenceParameter(PreprocessRequest):
    def __init__(self, params: Dict[str, Any]):
        if not params:
            raise ValueError("params cannot be empty")
        self.params = params

    def preprocess(self, request: Dict, id: Optional[str] = None) -> Dict:
        return deep_merge(request, self.params)


class InjectSystemMessage(PreprocessRequest):
    def __init__(self, system_message: str, logger: logging.Logger | None = None):
        if not system_message:
            raise ValueError("system_message cannot be empty")
        self.system_message = system_message
        self.logger = logger or logging.getLogger(__name__)

    def preprocess(self, request: Dict, id: Optional[str] = None) -> Dict:
        """
        Prepend system message into the payload for existing message or insert as a new system message.
        """
        if request.get("messages"):
            msg = request["messages"][0]
            if msg.get("role") == "system":
                # Prefix the first message with the custom message
                request["messages"][0]["content"] = f"{self.system_message} {msg['content']}"
            else:
                # Add new system message
                request["messages"].insert(0, {"role": "system", "content": self.system_message})
        elif request.get("prompt"):
            request["prompt"] = f"{self.system_message} {request['prompt']}"
        else:
            prefix = "Request:"
            if id:
                prefix = f"Request {id}:"
            self.logger.warning(
                f"{prefix} Custom system message was not added to request due to unexpected format: missing prompt or messages"
            )
        return request


class TransformReasoningOutput(PostprocessResponse):
    """
    TransformReasoningOutput postprocess hook is primarily targeted for handling reasoning with
    Nemotron models which include reasoning context within the model output. Reasoning context is
    denoted with token <think>context</think> and is removed from the output and moved to a new
    response field `reasoning_content`.
    """

    def __init__(self, end_reasoning_token: Optional[str] = None):
        self.end_reasoning_token = end_reasoning_token

    def postprocess(self, response: Dict, id: Optional[str] = None) -> Dict:
        """
        Move reasoning tokens from output to a new field
        """
        for i, choice in enumerate(response.get("choices", [])):
            msg = choice.get("message")
            if msg and msg.get("role") == "assistant":
                content = msg.get("content")
                if not isinstance(content, str):
                    # Content can be None with function calling
                    continue

                split_content = content.rsplit(self.end_reasoning_token, 1)
                if len(split_content) == 2:
                    # Add last token back after split
                    response["choices"][i]["message"]["reasoning_content"] = split_content[0] + self.end_reasoning_token
                    response["choices"][i]["message"]["content"] = split_content[1]
            elif choice.get("text"):
                split_content = choice["text"].rsplit(self.end_reasoning_token, 1)
                if len(split_content) == 2:
                    choice["reasoning_content"] = split_content[0] + self.end_reasoning_token
                    choice["text"] = split_content[1]
        return response


def new_hooks(
    params: InferenceHookParams | None,
    model_format: ModelFormat | None = None,
    logger: logging.Logger | None = None,
) -> tuple[list[PreprocessRequest], list[PostprocessResponse]]:
    """Build the standard online generation hooks used by SDK and service flows.

    ``model_format`` is deprecated and ignored. The structured output mode set here is only a
    starting point; preflight detection replaces it with whatever the endpoint actually honours.
    """
    from nhx_evals_sdk.structured_output import InferenceStructuredOutput, default_structured_output_mode

    _ = model_format  # Deprecated: retained so existing callers keep working.

    log_hook = LogHook(logger)
    preprocess_hooks: list[PreprocessRequest] = []
    postprocess_hooks: list[PostprocessResponse] = [log_hook]

    # System prompt injection - must be first to prepend system message
    if params and params.system_prompt:
        preprocess_hooks.append(InjectSystemMessage(params.system_prompt, logger))

    if params and params.inference:
        preprocess_hooks.append(AddInferenceParameter(params.inference.model_dump(mode="json", exclude_none=True)))

    if params and params.structured_output:
        preprocess_hooks.append(
            InferenceStructuredOutput(
                default_structured_output_mode(),
                params.structured_output,
                # Provisional: the endpoint has not been probed yet. Marking it unresolved makes a
                # generation path that never probes warn instead of silently emitting this guess.
                resolved=False,
            )
        )

    preprocess_hooks.append(log_hook)

    if params and params.reasoning and params.reasoning.end_token:
        postprocess_hooks.append(TransformReasoningOutput(params.reasoning.end_token))

    return preprocess_hooks, postprocess_hooks


def new_inference_client(model: Model, api_key: str | None = None) -> AsyncOpenAI:
    """
    Initialize a new client for inference
    """

    # The client appends the route to its base URL, so the base carries no query string: with one,
    # the request would go to the base path itself. `make_inference_request` puts the query on
    # each request.
    parsed_url = urlparse(model.url)._replace(query="", fragment="")
    if urlparse(model.url).query:
        # The HTTP libraries log request URLs and query parameters themselves.
        redact_url_queries_in_http_logs()
    # Make sure the base_url does not end in /completions or /chat/completions
    for suffix in ["/chat/completions", "/completions"]:
        if parsed_url.path.endswith(suffix):
            parsed_url = parsed_url._replace(path=parsed_url.path[: -1 * len(suffix)])
    base_url = urlunparse(parsed_url)

    return AsyncOpenAI(
        base_url=base_url,
        # Sometimes, a fake key is still required for the OpenAI client to work.
        api_key=api_key or model.api_key or PLACEHOLDER_INFERENCE_API_KEY,
        # Defer retry to resilience
        max_retries=0,
    )


def _sendable_query(raw_query: str) -> bytes:
    """Return a URL's query string as it goes on the wire: unchanged, with non-ASCII and spaces encoded.

    Existing escapes, repeated names and empty values stay exactly as written, since a signature
    can cover the encoded query. Only characters that cannot appear in a URL are percent-encoded.
    """
    return "".join(
        character if character.isascii() and not character.isspace() else quote(character) for character in raw_query
    ).encode("ascii")


def _sending_url_query(client: AsyncOpenAI, raw_query: str) -> AsyncOpenAI:
    """Return a copy of a client that puts a model URL's query string on each request it starts.

    The OpenAI client takes query parameters as a mapping, which drops a repeated name and an
    empty value and encodes the rest again, so the query is put on the request itself. This is
    the one place it is added, for a client built here and for one the caller supplied alike.

    The copy shares the original's HTTP client. The query is added when the OpenAI client has
    built a request and before it is sent, so it goes to the configured endpoint only: a
    redirect is followed inside the HTTP client, to the URL the redirect names.
    """
    sending_client = client.copy()
    prepare_request = sending_client._prepare_request
    query = _sendable_query(raw_query)

    async def prepare_request_with_query(request: httpx.Request) -> None:
        await prepare_request(request)
        # Ahead of any parameters the request adds itself.
        request.url = request.url.copy_with(query=query + b"&" + request.url.query if request.url.query else query)

    sending_client._prepare_request = prepare_request_with_query  # ty: ignore[invalid-assignment]
    return sending_client


async def make_inference_request(
    model: Model,
    request: dict,
    max_retries: int | None = 3,
    *,
    client: AsyncOpenAI | None = None,
    api_key: str | None = None,
    default_headers: dict | None = None,
    timeout: float | None = None,
) -> dict:
    """Run inference on a model. See ``_make_inference_request`` for the arguments.

    When the model URL has a query string, an error raised here is checked for it first: a signed
    URL keeps a credential there, and the error's text reaches logs and saved row errors. An
    error that carries it, anywhere in its chain, is replaced by a ``RuntimeError`` without it.
    """
    if not urlparse(model.url).query:
        return await _make_inference_request(
            model,
            request,
            max_retries,
            client=client,
            api_key=api_key,
            default_headers=default_headers,
            timeout=timeout,
        )
    try:
        return await _make_inference_request(
            model,
            request,
            max_retries,
            client=client,
            api_key=api_key,
            default_headers=default_headers,
            timeout=timeout,
        )
    except ResilienceCancelledError:
        raise
    except Exception as error:
        redacted_error = safe_error(error, urls=[model.url])
        if redacted_error is error:
            raise
        if isinstance(error, ClientInferenceError):
            # Callers branch on this type and its status: a judge retries a 400 with another
            # token parameter, and `ignore_request_failure` covers it.
            redacted_error = error.with_message(redact_url_queries(str(error), urls=[model.url]))
        raise redacted_error from None


async def _make_inference_request(
    model: Model,
    request: dict,
    max_retries: int | None = 3,
    *,
    client: AsyncOpenAI | None = None,
    api_key: str | None = None,
    default_headers: dict | None = None,
    timeout: float | None = None,
) -> dict:
    """
    Helper to run inference on a model with a given prompt.

    Requests use the OpenAI-compatible wire format. ``Model.format`` is deprecated and has no
    effect here; structured output support is probed from the endpoint.

    Args:
        model: The Model to run inference on.
        request: The request to run. Can be a completion or a chat request.
        max_retries: Maximum number of retries for the request.
        client: AsyncOpenAI client to use for inference requests.
        api_key: Optional explicit API key. If provided, overrides the placeholder.
                 If not provided, uses placeholder (caller must resolve api_key_secret).
        timeout: Optional request timeout in seconds. If None, client default behavior is used.

    Returns:
        The result of the inference.
    """
    log = get_logger()

    model_id = model.name
    extra_headers = merge_default_headers(model, default_headers)

    raw_query = urlparse(model.url).query
    if raw_query:
        # Before the first request, and also when the caller supplies its own client. This
        # function's own logger is covered too: it logs provider error bodies and tracebacks.
        redact_url_queries_in_http_logs(log)

    def safe_text(text: str) -> str:
        """Return text for a log line or an error, without this model URL's query string."""
        return redact_url_queries(text, urls=[model.url]) if raw_query else text

    if client:
        inference_client = client
    else:
        inference_client = new_inference_client(model, api_key=api_key)
    # Requests go through a copy that adds the URL's query string, whoever built the client.
    sending_client = _sending_url_query(inference_client, raw_query) if raw_query else inference_client
    # Used in logs, error text and the retry key only, so it carries no query string: a signed URL
    # keeps its credential there.
    base_url = str(inference_client.base_url).split("?", 1)[0]

    # To distinguish between completions and chat completions, we look at the request body.
    # TODO: add typing for the request.
    max_attempts = max(1, (max_retries if max_retries is not None else 0) + 1)

    request_body = {"model": model_id, **request}
    if timeout:
        request_body["timeout"] = timeout

    endpoint_key = endpoint_identity(base_url, model_id=model_id, auth_identity=inference_client.api_key)
    try:
        log.info(
            "Making request to %s: %s",
            escape_log_value(base_url),
            escape_log_value(str({"model": model_id, **request})),
        )

        requests_log = requests_log_var.get([])
        if extra_headers:
            request_body["extra_headers"] = extra_headers

        fn = sending_client.chat.completions.create if "messages" in request else sending_client.completions.create
        # ty cannot bind `fn`'s ParamSpec because `fn` is selected at runtime
        # (chat vs text completions), so the spread body cannot be validated here.
        try:
            completion = await run_with_resilience(
                endpoint_key,
                fn,  # ty: ignore[invalid-argument-type]
                max_attempts=max_attempts,
                **request_body,  # ty: ignore[invalid-argument-type]
            )
            if not isinstance(completion, (ChatCompletion, Completion)):
                # A request with ``stream`` set gets a stream back, which this function can't log or return.
                await completion.close()
                raise StreamingNotSupportedError(
                    f"streaming is not supported here; the server returned a {type(completion).__name__}"
                )
        except Exception as error:
            requests_log.append(failed_request_log(redact_request_for_logging(request_body), error, urls=[model.url]))
            raise
        logged_request_body = redact_request_for_logging(request_body)
        requests_log.append({"request": logged_request_body, "response": completion.model_dump()})
        return completion.model_dump()

    except openai.APIConnectionError as e:
        log.warning(
            "Error connecting to inference server at %s, cause: %s",
            escape_log_value(base_url),
            escape_log_value(safe_text(str(e.__cause__))),
        )
        raise RuntimeError(f"Error connecting to inference server at {base_url}") from e
    except openai.RateLimitError as e:
        log.warning("Rate limit exceeded when issuing inference requests for %s", escape_log_value(model_id))
        raise RuntimeError(f"Rate limit exceeded when issuing inference requests for {model_id}") from e
    except openai.BadRequestError as e:
        if "guided_json is unsupported" in str(e):
            raise ClientInferenceError(e, "Verify whether the model version supports structured outputs.")
        raise ClientInferenceError(e, f"base_url: {base_url}, model_id: {model_id}")
    except openai.APIStatusError as e:
        exception = ClientInferenceError(e, f"base_url: {base_url}, model_id: {model_id}")
        # The provider's error body is in this message, and it can echo the query it was sent.
        log.warning("%s", escape_log_value(safe_text(str(exception))))
        raise exception
    except (ResilienceCancelledError, StreamingNotSupportedError):
        # Preserve cancellation semantics for callers coordinating task/group shutdown, and the
        # streaming error, which says what to change in the request.
        raise
    except Exception as e:
        # TODO: it maybe is sharing too much information to expose this error if it
        # ends up propagating back to the user
        # RRA: Better to err on sharing too much information than too little.
        if raw_query:
            # No traceback: it would print every error in the chain as it was raised.
            log.error(  # noqa: TRY400
                "Unexpected error making completion request to %s: %s",
                escape_log_value(model_id),
                escape_log_value(str(safe_error(e, urls=[model.url]))),
            )
        else:
            log.exception("Unexpected error making completion request to %s", escape_log_value(model_id))
        raise RuntimeError(f"Unexpected error making completion request to {model_id}") from e
    finally:
        if not client:
            # Close instantiated client scoped to function
            await inference_client.close()


def preprocess_request(request: dict, hooks: list[PreprocessRequest], id: Optional[str] = None) -> Dict:
    """
    Applies preprocessing hooks to request. Hooks are applied in order.
    """
    for hook in hooks:
        request = hook.preprocess(request, id=id)
    return request


def process_output(response: dict, hooks: list[PostprocessResponse], id: Optional[str] = None) -> str:
    """
    Applies postprocessing hooks to response before extracting the text from the full LM response.

    Args:
        response (dict): The full LLM response.
        id (str): Optional identifier of the response
        hooks (List[PostprocessResponse]): Optional hooks to apply for postprocessing of the response. Hooks are applied in order.
    Returns:
        str: The text extracted from the response based on endpoint type.
    """
    for hook in hooks:
        response = hook.postprocess(response, id=id)

    if not ("choices" in response and len(response["choices"]) > 0):
        raise ValueError("Invalid response format: No choices found in the response.")

    if ("message" in response["choices"][0]) and ("content" in response["choices"][0]["message"]):
        # Return text from chat-completion response
        return response["choices"][0]["message"]["content"]
    elif "text" in response["choices"][0]:
        # Return text from completion response
        return response["choices"][0]["text"]
    else:
        # If neither field is present, raise an error
        raise ValueError(f"Invalid response format: No text found in the response {response}.")


def deep_merge(request: Dict[str, Any], params: Dict[str, Any]) -> Dict[str, Any]:
    """Merge provider request params into an existing request.

    Nested dictionaries are merged recursively so provider-specific payloads such as
    ``extra_body.nvext`` can combine user-specified options with evaluator-added fields.

    Example:
    request = {"extra_body": {"nvext": {"max_thinking_tokens": 256}}}
    params = {"extra_body": {"nvext": {"guided_json": {...}}}}

    A plain ``request.update(params)`` would replace the entire ``extra_body`` payload and drop
    ``max_thinking_tokens``. This helper preserves both keys under ``extra_body.nvext``.

    Non-dict values are overwritten by the newer params.
    """
    merged = request.copy()

    for key, value in params.items():
        current = merged.get(key)
        if isinstance(current, dict) and isinstance(value, dict):
            merged[key] = deep_merge(current, value)
        else:
            merged[key] = value
    return merged
