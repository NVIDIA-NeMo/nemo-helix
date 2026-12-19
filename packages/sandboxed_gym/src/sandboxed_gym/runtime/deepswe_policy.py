# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0


"""Single-delivery Responses checks shared by the DeepSWE driver and Gym host."""

import json
import urllib.error
import urllib.request
import uuid
from urllib.parse import urlsplit

MODEL = "azure/openai/gpt-6-luna"
ROUTE = "/apis/inference-gateway/v2/workspaces/deepswe-e2e/provider/deepswe-live/-/v1"


class _RejectRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


_post = urllib.request.build_opener(_RejectRedirect).open


def require_origin(endpoint: str) -> str:
    url = urlsplit(endpoint)
    if (
        url.scheme != "https"
        or not url.hostname
        or url.username is not None
        or endpoint != "https://" + url.netloc
        or "\\" in endpoint
        or not endpoint.isascii()
        or any(c.isspace() for c in endpoint)
    ):
        raise ValueError("Expected a gateway HTTPS origin")
    return endpoint


def probe(url: str, key: str, model: str, stage: str) -> dict:
    """Only a completed Luna response with explicit effort and usage is evidence."""
    if not url.endswith(ROUTE) or model != MODEL or not key.strip() or stage not in ("preflight", "startup"):
        raise ValueError("Missing or incorrect DeepSWE provider route")
    require_origin(url.removesuffix(ROUTE))
    request_id = f"deepswe-{stage}-{uuid.uuid4().hex}"
    body = dict(model=model, input="Reply OK.", reasoning={"effort": "xhigh"}, max_output_tokens=256, stream=False)
    request = urllib.request.Request(
        url + "/responses",
        data=json.dumps(body).encode(),
        method="POST",
        headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json", "X-Request-Id": request_id},
    )
    try:
        with _post(request, timeout=60) as response:
            data = json.loads(response.read(1 << 20))
        usage = data["usage"]
        counts = [usage[k] for k in ("input_tokens", "output_tokens", "total_tokens")]
        if (
            data["status"] == "completed"
            and data["model"] == MODEL
            and data["reasoning"]["effort"] == "xhigh"
            and all(type(n) is int and n >= 0 for n in counts)
            and 0 < counts[2] == counts[0] + counts[1]
        ):
            return dict(stage=stage, request_id=request_id, tokens=counts[2])
    except (OSError, ValueError, TypeError, KeyError):
        pass
    raise ValueError("DeepSWE Responses probe failed")
