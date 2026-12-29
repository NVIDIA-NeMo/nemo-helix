# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Default completion limit for LLM judges."""

import logging
import re
from collections.abc import Awaitable, Callable
from itertools import pairwise

from nhx_evals_sdk.inference import ClientInferenceError

_logger = logging.getLogger(__name__)

#: Default judge completion limit, then the smaller limits to try when the endpoint rejects it.
#: The last step is the former default, so a judge that fit within it still works.
DEFAULT_JUDGE_TOKEN_LIMITS = (16_384, 4_096, 1_024)

MAX_TOKENS_UNSUPPORTED = "'max_tokens' is not supported with this model"

_LIMIT_FIELDS = frozenset({"max_tokens", "max_completion_tokens"})

_REQUEST_REJECTED_STATUS_CODES = frozenset({400, 413, 422})

#: The model ran, then used up its completion limit or wrote invalid JSON. Some providers report
#: this as a 400, and ``json_validate_failed`` bodies quote the judge's own answer.
_MODEL_ALREADY_RAN = re.compile(
    r"json_validate_failed|(output (token )?limit|max(imum)?[ _]((completion|output)[ _])?tokens)( (was|were|has been|have been))? reached"
)


def _may_exceed_token_limit(error: ClientInferenceError) -> bool:
    """Whether a smaller completion limit could fix a rejected request.

    Providers word this error differently, so match loosely, because a missed one breaks a judge with
    a small context window. Match only the provider's own text: the full message also names the
    endpoint and model. A false match sends up to two more requests, which take time from the LLM
    judge's scoring deadline and may run the model again.

    An error from after the model ran never steps down: a smaller limit can't fix it.
    """
    message = error.detail.lower()
    return (
        error.status_code in _REQUEST_REJECTED_STATUS_CODES
        and MAX_TOKENS_UNSUPPORTED not in message
        and not _MODEL_ALREADY_RAN.search(message)
        and ("token" in message or "context" in message)
    )


async def send_with_default_token_limit(send: Callable[[dict], Awaitable[dict]], request: dict) -> dict:
    """Send a judge request, adding the default completion limit when none is configured.

    A configured limit is sent once, unchanged. Each request starts from the full default, so a
    long prompt in one row never lowers the limit for the others.
    """
    if _LIMIT_FIELDS & set(request.get("extra_body") or {}):
        # The OpenAI client merges ``extra_body`` over the request, so drop any other limit.
        return await send({key: value for key, value in request.items() if key not in _LIMIT_FIELDS})
    if _LIMIT_FIELDS & set(request):
        return await send(request)

    for limit, smaller_limit in pairwise(DEFAULT_JUDGE_TOKEN_LIMITS):
        try:
            return await send({**request, "max_tokens": limit})
        except ClientInferenceError as error:
            if not _may_exceed_token_limit(error):
                raise
            _logger.warning(
                "The judge endpoint rejected the default completion limit of %d tokens. Retrying with %d. "
                "Set `inference.max_tokens` on the judge metric to avoid the extra request.",
                limit,
                smaller_limit,
            )
    return await send({**request, "max_tokens": DEFAULT_JUDGE_TOKEN_LIMITS[-1]})
