# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Post-run action that notifies a webhook when an agent finishes."""

from __future__ import annotations

import html
import json
import os
from typing import Any, ClassVar, Literal, Self

import httpx
from nemo_helix_plugin.agents.post_run_actions import PostRunActionContext
from pydantic import BaseModel, ConfigDict, Field, HttpUrl, model_validator

_SLACK_TEXT_LIMIT = 3000
_TIMEOUT_SECONDS = 30.0


class WebhookConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    url: HttpUrl | None = Field(default=None, description="Webhook URL, stored on the job in plaintext.")
    url_env: str | None = Field(
        default=None,
        description="Environment variable that holds the webhook URL. Bind it to a secret in the run's environment.",
    )
    format: Literal["json", "slack"] = Field(
        default="json", description="`slack` sends the `text` payload a Slack incoming webhook accepts."
    )

    @model_validator(mode="after")
    def _require_one_url(self) -> Self:
        if (self.url is None) == (self.url_env is None):
            raise ValueError("Set exactly one of 'url' and 'url_env'.")
        return self

    def resolve_url(self) -> str:
        if self.url is not None:
            return str(self.url)
        url = os.environ.get(self.url_env or "")
        if not url:
            raise ValueError(f"Webhook URL variable {self.url_env!r} is not set in the job's environment.")
        return url


class WebhookPostRunAction:
    """POST the run's outcome to a webhook."""

    title: ClassVar[str] = "Webhook"
    description: ClassVar[str] = "Send the agent's output to a webhook or a Slack incoming webhook."
    config_model: ClassVar[type[BaseModel]] = WebhookConfig

    def after_invoke(self, context: PostRunActionContext) -> None:
        config = WebhookConfig.model_validate(context.config)
        payload = _slack_payload(context) if config.format == "slack" else _json_payload(context)
        try:
            response = httpx.post(config.resolve_url(), json=payload, timeout=_TIMEOUT_SECONDS)
        except (httpx.HTTPError, httpx.InvalidURL) as exc:
            raise RuntimeError(f"Webhook request failed: {type(exc).__name__}") from None
        if not response.is_success:
            raise RuntimeError(f"Webhook returned HTTP {response.status_code}.")


def _json_payload(context: PostRunActionContext) -> dict[str, Any]:
    return {
        "agent": context.agent_name,
        "workspace": context.ctx.workspace,
        "job": context.ctx.job_id,
        "status": context.fabric_result.status,
        "output": context.fabric_result.output,
    }


def _slack_payload(context: PostRunActionContext) -> dict[str, Any]:
    result = context.fabric_result
    output = result.response if result.response is not None else result.output
    text = output if isinstance(output, str) else json.dumps(output, default=str)
    if len(text) > _SLACK_TEXT_LIMIT:
        text = f"{text[:_SLACK_TEXT_LIMIT]}…"
    return {"text": f"*{context.agent_name}* finished ({context.ctx.job_id})\n{html.escape(text, quote=False)}"}
