# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Convert local Codex and Claude Code text transcripts to Intake spans."""

import json
from datetime import datetime
from pathlib import Path
from typing import Literal

from nemo_helix_plugin.intake.types import DirectSpanInput
from pydantic import JsonValue

LocalHistorySource = Literal["codex", "claude"]


def _message_text(content: object) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(
            block["text"]
            for block in content
            if isinstance(block, dict)
            and block.get("type") in ("text", "input_text", "output_text")
            and isinstance(block.get("text"), str)
        )
    return ""


def read_session(path: Path, source: LocalHistorySource, *, project_path: Path | None = None) -> list[DirectSpanInput]:
    """Read top-level messages and group them under one root span per session."""
    session_id = path.stem
    cwd = None
    spans: dict[str, DirectSpanInput] = {}
    line_number = 0
    try:
        with path.open(encoding="utf-8") as stream:
            for line_number, line in enumerate(stream, start=1):
                if not line.strip():
                    continue
                record = json.loads(line)
                if not isinstance(record, dict):
                    raise ValueError("expected a JSON object")
                if source == "codex":
                    message = record.get("payload")
                    if not isinstance(message, dict):
                        continue
                    if record.get("type") == "session_meta":
                        session_id = message.get("id") or session_id
                        cwd = message.get("cwd")
                        if project_path is not None and (
                            not isinstance(cwd, str) or not Path(cwd).is_relative_to(project_path)
                        ):
                            return []
                    if record.get("type") != "response_item" or message.get("type") != "message":
                        continue
                    role = message.get("role")
                    message_id = str(line_number)
                else:
                    role = record.get("type")
                    message = record.get("message")
                    if not isinstance(message, dict) or record.get("isSidechain") or record.get("isMeta"):
                        continue
                    session_id = record.get("sessionId") or session_id
                    cwd = record.get("cwd") or cwd
                    message_id = record.get("uuid") or str(line_number)
                if role not in ("user", "assistant"):
                    continue
                if project_path is not None and not isinstance(cwd, str):
                    continue
                message_text = _message_text(message.get("content"))
                if not message_text.strip():
                    continue
                timestamp = record.get("timestamp")
                if not isinstance(timestamp, str):
                    raise ValueError("message is missing its timestamp")
                started_at = datetime.fromisoformat(timestamp)
                if started_at.tzinfo is None:
                    raise ValueError("message timestamp must include a UTC offset")
                trace_id = f"{source}:{session_id}"
                span_id = f"{trace_id}:message:{message_id}"
                attributes: dict[str, JsonValue] = {"gen_ai.agent.name": source, "nemo.step_id": line_number}
                if isinstance(cwd, str):
                    attributes["project"] = cwd
                if isinstance(message.get("model"), str):
                    attributes["gen_ai.request.model"] = message["model"]
                spans[span_id] = DirectSpanInput(
                    span_id=span_id,
                    trace_id=trace_id,
                    session_id=session_id,
                    parent_span_id=trace_id,
                    name=role,
                    kind="LLM" if role == "assistant" else "CHAIN",
                    started_at=started_at,
                    input=message_text if role == "user" else None,
                    output=message_text if role == "assistant" else None,
                    attributes=attributes,
                )
    except (ValueError, OSError) as exc:
        raise ValueError(f"{path}:{line_number}: {exc}") from exc
    if not spans:
        return []
    messages = list(spans.values())
    root_attributes: dict[str, JsonValue] = {"gen_ai.agent.name": source}
    if isinstance(cwd, str):
        root_attributes["project"] = cwd
    trace_id = messages[0].trace_id
    return [
        DirectSpanInput(
            span_id=trace_id,
            trace_id=trace_id,
            session_id=messages[0].session_id,
            name=f"{source} session",
            kind="AGENT",
            started_at=min(span.started_at for span in messages),
            ended_at=max(span.started_at for span in messages),
            input=next((span.input for span in messages if span.input is not None), None),
            output=next((span.output for span in reversed(messages) if span.output is not None), None),
            attributes=root_attributes,
        ),
        *messages,
    ]
