# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Tool-call and tool-result rails for ``/checks``.

``tool_call`` rails check the tool calls a model returned; ``tool_result`` rails check the tool
results sent back to it. Only IORails runs them: LLMRails ignores them. So a check always runs them
on IORails, on an engine built from the config's tool rails alone (:func:`tool_rails_view`). That
works whichever engine runs the config's input and output rails, and whether or not IORails could
serve those.

The IGW guardrails plugin (``nemo_guardrails_plugin.tool_rails``) follows the same rules.
"""

from typing import Any, Dict, List, Optional

from nemoguardrails import Guardrails, RailsConfig
from nemoguardrails.guardrails.iorails import IORails
from nemoguardrails.rails.llm.options import (
    ActivatedRail,
    GenerationLog,
    GenerationResponse,
    RailsResult,
    RailStatus,
    RailType,
)
from nhx.guardrails.app.services.rails.iorails_headers import (
    carry_request_headers_through_queue,
    install_main_model_header_merge,
)

TOOL_RAIL_TYPES = (RailType.TOOL_RESULT, RailType.TOOL_CALL)


def tool_rail_flows(config: RailsConfig, rail_type: RailType) -> List[str]:
    """Every flow the config runs for ``rail_type``: the global ones, then each tool's, without repeats."""
    section = getattr(config.rails, rail_type.value)
    flows = list(section.flows or [])
    for per_tool_flows in (section.per_tool or {}).values():
        flows.extend(per_tool_flows)
    return list(dict.fromkeys(flows))


def has_tool_rails(config: RailsConfig) -> bool:
    return any(tool_rail_flows(config, rail_type) for rail_type in TOOL_RAIL_TYPES)


def tool_rails_view(config: RailsConfig) -> RailsConfig:
    """The config reduced to what its tool rails need: models, prompts, rail settings and tool rails.

    IORails refuses a config that has any rail it can't run, so an engine for the tool rails can't be
    built from a config whose input or output rails need LLMRails. Leaving those rails out lets the
    tool rails run on IORails anyway.

    Raises ``ValueError`` when IORails can't run the tool rails either, such as a regex tool rail
    listed under ``flows`` (regex tool rails are per tool only).
    """
    dumped = config.model_dump(mode="json", exclude_none=True)
    rails = dumped.get("rails", {})
    view = RailsConfig.model_validate(
        {
            "models": dumped.get("models", []),
            "prompts": dumped.get("prompts"),
            "rails": {key: rails[key] for key in ("config", "tool_call", "tool_result") if key in rails},
        }
    )
    if (reason := IORails.unsupported_reason(view)) is not None:
        raise ValueError(f"The guardrail config's tool rails can't run: {reason}")
    return view


def create_tool_rails_engine(config: RailsConfig) -> Guardrails:
    """An IORails engine that runs the tool rails of ``config`` and nothing else."""
    install_main_model_header_merge()
    engine = Guardrails(tool_rails_view(config), require_iorails=True)
    carry_request_headers_through_queue(engine)
    return engine


def current_tool_exchange(messages: List[dict]) -> Optional[List[dict]]:
    """The tool exchange the messages send back to the model, or None when they send none.

    That is the last assistant message with ``tool_calls`` and the ``role: "tool"`` messages after it,
    when no assistant reply has followed them.
    """
    for index in range(len(messages) - 1, -1, -1):
        message = messages[index]
        if not isinstance(message, dict) or message.get("role") != "assistant":
            continue
        if not message.get("tool_calls"):
            return None
        results = [m for m in messages[index + 1 :] if isinstance(m, dict) and m.get("role") == "tool"]
        return [message, *results] if results else None
    return None


def latest_tool_calls(messages: List[dict]) -> Optional[List[dict]]:
    """The last message, when it is an assistant message carrying tool calls, as a one-message list."""
    if messages and isinstance(messages[-1], dict):
        last = messages[-1]
        if last.get("role") == "assistant" and last.get("tool_calls"):
            return [last]
    return None


def without_tool_traffic(messages: List[dict]) -> List[dict]:
    """The conversation with its tool calls and tool results taken out.

    LLMRails skips its input rails when the history holds a tool exchange, so a check would pass a
    message no rail looked at. Tool traffic has rails of its own, so the other rails only need the
    text: tool results are dropped, and so are assistant turns that only call tools.
    """
    kept = []
    for message in messages:
        if not isinstance(message, dict):
            kept.append(message)
            continue
        if message.get("role") == "tool":
            continue
        if message.get("role") == "assistant" and message.get("tool_calls"):
            if not message.get("content"):
                continue
            message = {key: value for key, value in message.items() if key != "tool_calls"}
        kept.append(message)
    return kept


def block_details(result: RailsResult) -> Optional[Dict[str, Any]]:
    """The reason and tool violations an IORails block reported, for the blocking rail's ``additional_info``."""
    details: Dict[str, Any] = {}
    if result.reason:
        details["reason"] = result.reason
    if result.tool_violations:
        details["tool_violations"] = [
            violation.model_dump(mode="json", exclude_none=True) for violation in result.tool_violations
        ]
    return details or None


async def run_tool_check(
    engine: Guardrails,
    config: RailsConfig,
    rail_type: RailType,
    messages: List[dict],
    tools: Optional[List[dict]],
) -> GenerationResponse:
    """Run one family of tool rails and report it like the rest of the check.

    Every flow of the family is reported as passed, up to the one that blocked, which carries the
    reason and tool violations IORails gave.
    """
    result = await engine.check_async(
        messages,
        rail_types=[rail_type],
        tools=tools if rail_type is RailType.TOOL_CALL else None,
    )
    blocked = result.status is RailStatus.BLOCKED
    activated_rails: List[ActivatedRail] = []
    for flow in tool_rail_flows(config, rail_type):
        is_blocking_rail = blocked and flow == result.rail
        activated_rails.append(
            ActivatedRail(
                type=rail_type.value,
                name=flow,
                stop=is_blocking_rail,
                additional_info=block_details(result) if is_blocking_rail else None,
            )
        )
        if is_blocking_rail:
            break
    else:
        if blocked:
            activated_rails.append(
                ActivatedRail(
                    type=rail_type.value,
                    name=result.rail or rail_type.value,
                    stop=True,
                    additional_info=block_details(result),
                )
            )

    return GenerationResponse(
        response=[{"role": "assistant", "content": result.content}],
        log=GenerationLog(activated_rails=activated_rails),
    )
