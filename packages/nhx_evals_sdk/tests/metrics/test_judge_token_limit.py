# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Completion limits sent by the LLM judge and the tunable RAG judge."""

from __future__ import annotations

import json
from collections.abc import Callable
from typing import Any

import httpx
import openai
import pytest
from metrics.helpers import compute_scores
from nhx_evals_sdk.inference import ClientInferenceError, make_inference_request
from nhx_evals_sdk.metrics.judge_token_limit import send_with_default_token_limit
from nhx_evals_sdk.metrics.llm_judge import LLMJudgeMetric
from nhx_evals_sdk.metrics.tunable_rag_evaluator import TunableRagEvaluatorMetric
from nhx_evals_sdk.values.models import Model
from nhx_evals_sdk.values.params import InferenceParams
from nhx_evals_sdk.values.scores import RangeScore, RegexScoreParser

Judge = LLMJudgeMetric | TunableRagEvaluatorMetric
Limits = dict[str, Any]

_ROW = {"inputs": {"instruction": "q"}, "reference": {"answer": "a"}}
_MAX_TOKENS_UNSUPPORTED = "'max_tokens' is not supported with this model. Use 'max_completion_tokens' instead."


def _model() -> Model:
    return Model(url="https://judge.example.test/v1", name="judge-model")


def _llm_judge(params: InferenceParams | None = None, **kwargs: Any) -> LLMJudgeMetric:
    # A regex score keeps the structured-output probe out of the captured requests.
    score = RangeScore(name="score", minimum=0, maximum=1, parser=RegexScoreParser(pattern=r"(\d)", method="search"))
    return LLMJudgeMetric(
        model=_model(),
        scores=[score],
        prompt_template={"messages": [{"role": "user", "content": "Rate it."}]},
        inference=params,
        **kwargs,
    )


def _rag_judge(params: InferenceParams | None = None) -> TunableRagEvaluatorMetric:
    return TunableRagEvaluatorMetric(model=_model(), default_scoring=False, inference=params)


both_judges = pytest.mark.parametrize("make_judge", [_llm_judge, _rag_judge])


def _rejection(message: str, status_code: int = 400) -> ClientInferenceError:
    response = httpx.Response(status_code, text=message, request=httpx.Request("POST", "https://judge.example.test"))
    return ClientInferenceError(openai.APIStatusError(message, response=response, body=None))


def _connect(judge: Judge, reject: Callable[[Limits], ClientInferenceError | None]) -> list[Limits]:
    """Give the judge a fake endpoint and return the list that records each request's limits."""
    sent: list[Limits] = []

    async def infer(model: Model, request: dict, max_retries: int | None, **kwargs: Any) -> dict:
        limits = {key: request[key] for key in ("max_tokens", "max_completion_tokens", "extra_body") if key in request}
        sent.append(limits)
        error = reject(limits)
        if error is not None:
            raise error
        return {"choices": [{"message": {"content": json.dumps({"score": 1, "reasoning": "ok"})}}]}

    judge.set_inference_fn(infer)
    return sent


def _context_window(window: int, prompt_tokens: int = 500) -> Callable[[Limits], ClientInferenceError | None]:
    def reject(limits: Limits) -> ClientInferenceError | None:
        (limit,) = limits.values()
        if prompt_tokens + limit <= window:
            return None
        return _rejection(
            f"'max_tokens' or 'max_completion_tokens' is too large: {limit}. This model's maximum context length is "
            f"{window} tokens and your request has {prompt_tokens} input tokens."
        )

    return reject


async def _score(judge: Judge) -> float:
    result = await compute_scores(judge, _ROW, {"output_text": "a"})
    return float(result.outputs[0].value)


@both_judges
@pytest.mark.parametrize(
    ("params", "expected"),
    [
        (None, {"max_tokens": 32_768}),
        (InferenceParams(temperature=0), {"max_tokens": 32_768}),
        (InferenceParams(max_tokens=512), {"max_tokens": 512}),
        (InferenceParams(max_completion_tokens=65_536), {"max_completion_tokens": 65_536}),
    ],
)
@pytest.mark.asyncio
async def test_default_and_configured_limits(
    make_judge: Callable[..., Judge], params: InferenceParams | None, expected: Limits
) -> None:
    judge = make_judge(params)
    sent = _connect(judge, lambda limits: None)
    assert await _score(judge) == 1
    assert sent == [expected]


@both_judges
@pytest.mark.parametrize(
    ("window", "expected"),
    [
        (65_536, [32_768]),
        (32_768, [32_768, 16_384]),
        (16_384, [32_768, 16_384, 4_096]),
        (8_192, [32_768, 16_384, 4_096]),
        (4_096, [32_768, 16_384, 4_096, 1_024]),
    ],
)
@pytest.mark.asyncio
async def test_default_steps_down_for_smaller_context_windows(
    make_judge: Callable[..., Judge], window: int, expected: list[int]
) -> None:
    judge = make_judge()
    sent = _connect(judge, _context_window(window))
    # Every row starts from the full default, so scores don't depend on row order.
    for _ in range(2):
        assert await _score(judge) == 1
    assert sent == [{"max_tokens": limit} for limit in expected] * 2


@both_judges
@pytest.mark.parametrize(
    ("status_code", "message"),
    [
        (400, "max_tokens is too large: 16384. This model supports at most 4096 completion tokens."),
        (400, "This model's maximum context length is 8192 tokens. However, you requested 16884 tokens."),
        (413, "Request too large for model: tokens per minute limit exceeded."),
        (422, "`inputs` tokens + `max_new_tokens` must be <= 8192."),
        (
            400,
            "This model's maximum context length is 8192 tokens. However, you requested 16884 tokens (500 in the "
            "messages, 16384 in the completion). Please reduce the length of the messages or completion.",
        ),
        (400, "The input (500 tokens) plus max_tokens (16384) exceeds the output limit and context window."),
        (400, "`max_tokens` must be less than or equal to `8192`, the maximum value for this model."),
        (400, "max_tokens: 16384 > 8192, which is the maximum allowed number of output tokens."),
        (400, "Invalid max_tokens value, the valid range of max_tokens is [1, 8192]."),
        (400, "Please shorten the prompt. Code: context_length_exceeded"),
        (
            422,
            '{"detail": [{"type": "less_than_equal", "loc": ["body", "max_tokens"], '
            '"msg": "Input should be less than or equal to 8192", "input": 16384}]}',
        ),
    ],
)
@pytest.mark.asyncio
async def test_default_steps_down_for_provider_error_wordings(
    make_judge: Callable[..., Judge], status_code: int, message: str
) -> None:
    judge = make_judge()
    sent = _connect(judge, lambda limits: _rejection(message, status_code) if limits["max_tokens"] > 4_096 else None)
    assert await _score(judge) == 1
    assert sent == [{"max_tokens": 32_768}, {"max_tokens": 16_384}, {"max_tokens": 4_096}]


@pytest.mark.parametrize("field", ["max_tokens", "max_completion_tokens"])
@both_judges
@pytest.mark.asyncio
async def test_limit_in_extra_body_replaces_the_default(make_judge: Callable[..., Judge], field: str) -> None:
    judge = make_judge(InferenceParams.model_validate({"extra_body": {field: 8_192}}))
    sent = _connect(judge, lambda limits: None)
    assert await _score(judge) == 1
    # No top-level limit is added, so the endpoint gets only the one from ``extra_body``.
    assert sent == [{"extra_body": {field: 8_192}}]


@pytest.mark.parametrize("field", ["max_tokens", "max_completion_tokens"])
@both_judges
@pytest.mark.asyncio
async def test_limit_in_extra_body_replaces_a_top_level_limit(make_judge: Callable[..., Judge], field: str) -> None:
    judge = make_judge(InferenceParams.model_validate({"max_tokens": 100, "extra_body": {field: 8_192}}))
    sent = _connect(judge, lambda limits: None)
    assert await _score(judge) == 1
    assert sent == [{"extra_body": {field: 8_192}}]


@pytest.mark.parametrize("field", ["max_tokens", "max_completion_tokens"])
@both_judges
@pytest.mark.asyncio
async def test_configured_limit_is_never_lowered(make_judge: Callable[..., Judge], field: str) -> None:
    # The same value as the default, to check that the source of the limit decides, not its size.
    judge = make_judge(InferenceParams.model_validate({field: 32_768}))
    sent = _connect(judge, _context_window(8_192))
    if isinstance(judge, LLMJudgeMetric):
        with pytest.raises(ClientInferenceError, match="too large"):
            await _score(judge)
    else:
        assert await _score(judge) == 0
    assert sent == [{field: 32_768}]


@pytest.mark.parametrize(
    "message",
    [
        "Could not finish the message because max_tokens or model output limit was reached. "
        "Please try again with higher max_tokens.",
        '{"error": {"message": "Failed to generate JSON.", "code": "json_validate_failed", '
        '"failed_generation": "max completion tokens reached before generating a valid document"}}',
        # The judge's own words must not look like a size error.
        '{"error": {"message": "Failed to generate JSON.", "code": "json_validate_failed", '
        '"failed_generation": "The answer is supported by the context, so the score is 4. Limit reached."}}',
        "max_completion_tokens reached before the answer was complete.",
        "The maximum output tokens have been reached.",
    ],
)
@both_judges
@pytest.mark.asyncio
async def test_error_after_generation_is_not_retried_with_a_smaller_limit(
    make_judge: Callable[..., Judge], message: str
) -> None:
    judge = make_judge()
    sent = _connect(judge, lambda limits: _rejection(message))
    if isinstance(judge, LLMJudgeMetric):
        with pytest.raises(ClientInferenceError, match="reached"):
            await _score(judge)
    else:
        assert await _score(judge) == 0
    assert sent == [{"max_tokens": 32_768}]


@pytest.mark.parametrize(
    "error",
    [
        _rejection("Invalid JSON schema for response_format."),
        _rejection(
            "Invalid schema for response_format 'structured_output': In context=(), 'additionalProperties' is "
            "required to be supplied and to be false."
        ),
        _rejection(
            '{"detail": [{"type": "missing", "loc": ["body", "seed"], "msg": "Field required", '
            '"input": {"model": "judge-model", "max_tokens": 32768}}]}',
            status_code=422,
        ),
        _rejection("Invalid token.", status_code=401),
    ],
)
@both_judges
@pytest.mark.asyncio
async def test_unrelated_rejection_is_not_retried(
    make_judge: Callable[..., Judge], error: ClientInferenceError
) -> None:
    judge = make_judge()
    sent = _connect(judge, lambda limits: error)
    if isinstance(judge, LLMJudgeMetric):
        with pytest.raises(ClientInferenceError):
            await _score(judge)
    else:
        assert await _score(judge) == 0
    assert sent == [{"max_tokens": 32_768}]


@pytest.mark.parametrize("model_name", ["judge", "context-judge", "token-judge"])
@pytest.mark.asyncio
async def test_model_name_does_not_make_a_rejection_look_like_a_size_error(model_name: str) -> None:
    sent: list[int] = []

    def reject(request: httpx.Request) -> httpx.Response:
        sent.append(json.loads(request.content)["max_tokens"])
        return httpx.Response(400, text="Invalid JSON schema for response_format.")

    model = Model(url="https://judge.example.test/v1", name=model_name)
    async with openai.AsyncOpenAI(
        api_key="unused",
        base_url=model.url,
        max_retries=0,
        http_client=httpx.AsyncClient(transport=httpx.MockTransport(reject)),
    ) as client:

        async def send(request: dict) -> dict:
            return await make_inference_request(model, request, 0, client=client)

        # The message names the model, so matching on the whole message would step down here.
        with pytest.raises(ClientInferenceError, match=f"model_id: {model_name} "):
            await send_with_default_token_limit(send, {"messages": [{"role": "user", "content": "Rate it."}]})
    assert sent == [32_768]


@pytest.mark.asyncio
async def test_prompt_that_never_fits_reports_the_last_rejection() -> None:
    judge = _llm_judge()
    sent = _connect(judge, _context_window(8_192, prompt_tokens=8_000))
    with pytest.raises(ClientInferenceError, match="too large: 1024"):
        await _score(judge)
    assert sent == [{"max_tokens": limit} for limit in (32_768, 16_384, 4_096, 1_024)]


@pytest.mark.asyncio
async def test_llm_judge_renames_and_steps_down_with_one_limit_per_request() -> None:
    judge = _llm_judge()
    too_large = _context_window(8_192)

    def reject(limits: Limits) -> ClientInferenceError | None:
        return _rejection(_MAX_TOKENS_UNSUPPORTED) if "max_tokens" in limits else too_large(limits)

    sent = _connect(judge, reject)
    for _ in range(2):
        assert await _score(judge) == 1
    renamed = [{"max_completion_tokens": limit} for limit in (32_768, 16_384, 4_096)]
    assert sent == [{"max_tokens": 32_768}, *renamed, *renamed]


@pytest.mark.asyncio
async def test_llm_judge_renames_a_limit_in_extra_body() -> None:
    params = InferenceParams.model_validate({"extra_body": {"max_tokens": 8_192, "top_k": 1}})
    judge = _llm_judge(params)
    sent = _connect(
        judge, lambda limits: _rejection(_MAX_TOKENS_UNSUPPORTED) if "max_tokens" in limits["extra_body"] else None
    )
    for _ in range(2):
        assert await _score(judge) == 1
    # The first row learns the switch, and the second uses it right away.
    renamed = {"extra_body": {"max_completion_tokens": 8_192, "top_k": 1}}
    assert sent == [{"extra_body": {"max_tokens": 8_192, "top_k": 1}}, renamed, renamed]


@pytest.mark.asyncio
async def test_rag_judge_does_not_step_down_when_max_tokens_is_unsupported() -> None:
    judge = _rag_judge()
    sent = _connect(judge, lambda limits: _rejection(_MAX_TOKENS_UNSUPPORTED))
    assert await _score(judge) == 0
    assert sent == [{"max_tokens": 32_768}]
