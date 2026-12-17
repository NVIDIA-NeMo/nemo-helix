# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Project local transcripts into turn traces and observed child spans."""

import json
from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Literal

from nemo_helix_plugin.intake.types import DirectSpanInput
from pydantic import JsonValue

LocalHistorySource = Literal["codex", "claude"]
Record = dict[str, JsonValue]

# Older Codex rollouts serialize harness context as user-role response items.
_CODEX_CONTEXT_PREFIXES = (
    "<environment_context>",
    "<guardian_context_omission",
    "<external_codex_apps_",
    "# AGENTS.md instructions for ",
)


def _object(value: JsonValue) -> Record:
    return value if isinstance(value, dict) else {}


def _blocks(value: JsonValue) -> Iterator[Record]:
    if isinstance(value, list):
        yield from (block for block in value if isinstance(block, dict))


def _text(value: JsonValue, *, skip_codex_context: bool = False) -> str:
    if isinstance(value, str):
        return value.strip()
    return "\n".join(
        text
        for block in _blocks(value)
        if block.get("type") in ("text", "Text", "input_text", "output_text")
        and isinstance(text := block.get("text"), str)
        and not (skip_codex_context and text.lstrip().startswith(_CODEX_CONTEXT_PREFIXES))
    ).strip()


def _string(value: JsonValue) -> str | None:
    return value if isinstance(value, str) and value else None


def _timestamp(value: JsonValue) -> datetime:
    if not isinstance(value, str):
        raise ValueError("record is missing its timestamp")
    time = datetime.fromisoformat(value)
    if time.tzinfo is None:
        raise ValueError("record timestamp must include a UTC offset")
    return time


def _item_time(value: JsonValue, fallback: datetime) -> datetime:
    return datetime.fromtimestamp(value / 1000, tz=timezone.utc) if isinstance(value, int) else fallback


@dataclass
class _Turn:
    trace_id: str
    session_id: str
    source: LocalHistorySource
    cwd: str | None
    started_at: datetime
    ended_at: datetime | None = None
    prompt: str = ""
    reply: str = ""
    model: str | None = None
    status: str = "unknown"
    children: dict[str, DirectSpanInput] = field(default_factory=dict)

    def attributes(self) -> Record:
        attributes: Record = {"gen_ai.agent.name": self.source, "local_history.session_id": self.session_id}
        if self.cwd:
            attributes["project"] = self.cwd
        return attributes

    @property
    def intake_session_id(self) -> str:
        return f"local-history:{self.source}:{self.session_id}"

    def child(self, key: str, name: str, kind: str, started_at: datetime) -> DirectSpanInput:
        if key not in self.children:
            self.children[key] = DirectSpanInput(
                span_id=f"{self.trace_id}:{key}",
                trace_id=self.trace_id,
                session_id=self.intake_session_id,
                parent_span_id=self.trace_id,
                name=name,
                kind=kind,
                started_at=started_at,
                attributes=self.attributes(),
            )
        return self.children[key]

    def spans(self) -> list[DirectSpanInput]:
        if not self.prompt and not self.reply and not self.children:
            return []
        attributes = self.attributes()
        if self.model:
            attributes["gen_ai.request.model"] = self.model
        root = DirectSpanInput(
            span_id=self.trace_id,
            trace_id=self.trace_id,
            session_id=self.intake_session_id,
            name="codex-task" if self.source == "codex" else "claude-code-turn",
            kind="AGENT",
            status=self.status,
            started_at=self.started_at,
            ended_at=self.ended_at,
            input=self.prompt or None,
            output=self.reply or None,
            attributes=attributes,
        )
        return [root, *self.children.values()]


def _codex_tool(turn: _Turn, item: Record, event: Record, now: datetime) -> DirectSpanInput | None:
    item_id = _string(item.get("id"))
    if not item_id:
        return None
    match item.get("type"):
        case "CommandExecution":
            name = "exec_command"
            tool_input: JsonValue = {"command": item.get("command"), "cwd": item.get("cwd")}
            tool_output: JsonValue = item.get("aggregated_output")
        case "McpToolCall":
            name = _string(item.get("tool")) or "mcp"
            tool_input = item.get("arguments")
            tool_output = item.get("result")
        case "FileChange":
            name = "apply_patch"
            tool_input = item.get("changes")
            tool_output = {"stdout": item.get("stdout"), "stderr": item.get("stderr")}
        case _:
            return None
    start = _item_time(event.get("started_at_ms"), now)
    span = turn.child(f"tool:{item_id}", name, "TOOL", start)
    span.ended_at = max(start, _item_time(event.get("completed_at_ms"), now))
    span.input, span.output = tool_input, tool_output
    span.attributes["gen_ai.tool.name"] = name
    if item.get("status") in ("failed", "declined") or _object(tool_output).get("isError") is True:
        span.status = "error"
    elif item.get("status") in ("completed", "success"):
        span.status = "success"
    return span


def _function_arguments(value: JsonValue) -> JsonValue:
    if isinstance(value, str):
        try:
            return json.loads(value)
        except ValueError:
            pass
    return value


def _tool_signature(name: str, arguments: JsonValue) -> tuple[str, JsonValue]:
    if name in ("shell_command", "exec_command"):
        args = _object(arguments)
        return "exec_command", args.get("cmd") or args.get("command") or arguments
    if name.startswith("mcp__"):
        name = name.split("__", 2)[-1]
    return name, arguments


@dataclass
class _CodexFunctions:
    calls: dict[str, tuple[Record, datetime]] = field(default_factory=dict)
    outputs: dict[str, tuple[Record, datetime]] = field(default_factory=dict)
    native: list[tuple[set[str], DirectSpanInput]] = field(default_factory=list)

    def record(self, payload: Record, timestamp: JsonValue) -> None:
        call_id = _string(payload.get("call_id"))
        if call_id:
            records = self.calls if payload.get("type") == "function_call" else self.outputs
            records.setdefault(call_id, (payload, _timestamp(timestamp)))

    def add_missing_spans(self, turn: _Turn) -> None:
        # Match IDs first so a repeated call with equal arguments cannot consume
        # a native span whose ID is known to belong to a different call.
        matched: set[str] = set()
        unmatched_native: list[DirectSpanInput] = []
        for ids, span in self.native:
            matches = ids.intersection(self.calls) | {
                call_id for call_id, (payload, _) in self.calls.items() if _string(payload.get("id")) in ids
            }
            matched.update(matches)
            if not matches:
                unmatched_native.append(span)
        for call_id, (call, started) in self.calls.items():
            output = self.outputs.get(call_id)
            name = _string(call.get("name"))
            if call_id in matched or output is None or name is None:
                continue
            result, ended = output
            arguments = _function_arguments(call.get("arguments"))
            signature = _tool_signature(name, arguments)
            native_index = next(
                (
                    index
                    for index, span in enumerate(unmatched_native)
                    if span.started_at <= ended
                    and (span.ended_at or span.started_at) >= started
                    and _tool_signature(span.name, span.input) == signature
                ),
                None,
            )
            if native_index is not None:
                unmatched_native.pop(native_index)
                continue
            span = turn.child(f"function:{call_id}", name, "TOOL", started)
            span.ended_at = max(started, ended)
            span.input, span.output = arguments, result.get("output")
            span.attributes["gen_ai.tool.name"] = name
            if result.get("is_error") is True or _object(span.output).get("isError") is True:
                span.status = "error"


def _codex_turns(records: list[Record], session_id: str, cwd: str | None) -> Iterator[_Turn]:
    turn: _Turn | None = None
    native_prompts: dict[str, None] = {}
    explicit_turn = False
    functions = _CodexFunctions()
    for index, record in enumerate(records, 1):
        payload = _object(record.get("payload"))
        kind = payload.get("type")
        record_type = record.get("type")
        if record_type == "event_msg" and kind in ("task_started", "turn_started"):
            if turn is not None:
                functions.add_missing_spans(turn)
                yield turn
            turn_id = _string(payload.get("turn_id")) or str(index)
            turn = _Turn(
                f"codex:{session_id}:turn:{turn_id}", session_id, "codex", cwd, _timestamp(record.get("timestamp"))
            )
            native_prompts.clear()
            functions = _CodexFunctions()
            explicit_turn = True
            continue
        raw_user_message = record_type == "response_item" and kind == "message" and payload.get("role") == "user"
        if raw_user_message and (turn is None or (not explicit_turn and turn.reply)):
            # Legacy rollouts may only have raw messages.
            prompt = _text(payload.get("content"), skip_codex_context=True)
            if not prompt:
                continue
            if turn is not None:
                functions.add_missing_spans(turn)
                yield turn
            turn_id = _string(payload.get("id")) or str(index)
            turn = _Turn(
                f"codex:{session_id}:turn:{turn_id}", session_id, "codex", cwd, _timestamp(record.get("timestamp"))
            )
            turn.prompt = prompt
            native_prompts.clear()
            functions = _CodexFunctions()
            explicit_turn = False
        if turn is None:
            continue
        if record_type == "turn_context":
            turn.model = _string(payload.get("model")) or turn.model
        elif record_type == "event_msg":
            if kind in ("task_complete", "turn_complete", "turn_aborted"):
                turn.reply = _text(payload.get("last_agent_message")) or turn.reply
                turn.ended_at = max(turn.started_at, _timestamp(record.get("timestamp")))
                turn.status = "cancelled" if kind == "turn_aborted" else "success"
                functions.add_missing_spans(turn)
                yield turn
                turn = None
                continue
            item = _object(payload.get("item"))
            if kind == "user_message" or (kind == "item_completed" and item.get("type") == "UserMessage"):
                if prompt := _text(payload.get("message") if kind == "user_message" else item.get("content")):
                    native_prompts[prompt] = None
                    turn.prompt = "\n\n".join(native_prompts)
            elif kind == "item_completed":
                if item.get("type") == "AgentMessage":
                    if item.get("phase") != "commentary":
                        turn.reply = _text(item.get("content")) or turn.reply
                elif item.get("type") in ("CommandExecution", "McpToolCall", "FileChange"):
                    if span := _codex_tool(turn, item, payload, _timestamp(record.get("timestamp"))):
                        ids = {value for key in ("id", "call_id") if (value := _string(item.get(key)))}
                        functions.native.append((ids, span))
        elif record_type == "response_item" and kind == "message":
            if raw_user_message and not native_prompts and not turn.prompt:
                turn.prompt = _text(payload.get("content"), skip_codex_context=True)
            elif payload.get("role") == "assistant" and payload.get("phase") != "commentary":
                turn.reply = _text(payload.get("content")) or turn.reply
        elif record_type == "response_item" and kind in ("function_call", "function_call_output"):
            functions.record(payload, record.get("timestamp"))
    if turn is not None:
        functions.add_missing_spans(turn)
        yield turn


_CLAUDE_USAGE = {
    "input_tokens": "gen_ai.usage.input_tokens",
    "output_tokens": "gen_ai.usage.output_tokens",
    "cache_read_input_tokens": "gen_ai.usage.cache_read.input_tokens",
    "cache_creation_input_tokens": "gen_ai.usage.cache_write.input_tokens",
}


def _claude_turns(records: list[Record], session_id: str, cwd: str | None) -> Iterator[_Turn]:
    turn: _Turn | None = None
    seen_prompts: set[str] = set()
    model_text: dict[str, list[str]] = {}
    for index, record in enumerate(records, 1):
        role = record.get("type")
        if role not in ("user", "assistant") or record.get("isSidechain") or record.get("isMeta"):
            continue
        message = _object(record.get("message"))
        content = message.get("content")
        message_id = _string(record.get("uuid")) or str(index)
        if role == "user":
            results = [block for block in _blocks(content) if block.get("type") == "tool_result"]
            if results:
                if turn is not None:
                    for block in results:
                        tool_id = _string(block.get("tool_use_id"))
                        if tool_id and (tool := turn.children.get(f"tool:{tool_id}")) is not None:
                            result = block.get("content")
                            tool.output = _text(result) or result
                            tool.ended_at = max(tool.started_at, _timestamp(record.get("timestamp")))
                            tool.status = "error" if block.get("is_error") is True else "success"
                continue
            prompt = _text(content)
            if not prompt or message_id in seen_prompts or record.get("isCompactSummary"):
                continue
            seen_prompts.add(message_id)
            if turn is not None:
                yield turn
            now = _timestamp(record.get("timestamp"))
            turn = _Turn(
                f"claude:{session_id}:turn:{message_id}",
                session_id,
                "claude",
                _string(record.get("cwd")) or cwd,
                now,
                prompt=prompt,
            )
            model_text = {}
            continue
        if turn is None:
            continue
        now = _timestamp(record.get("timestamp"))
        model_id = _string(message.get("id")) or message_id
        response = turn.child(f"response:{model_id}", "chat", "LLM", now)
        model = _string(message.get("model"))
        if model:
            response.attributes["gen_ai.request.model"] = model
        for key, value in _object(message.get("usage")).items():
            if key in _CLAUDE_USAGE and isinstance(value, int) and not isinstance(value, bool) and value >= 0:
                response.attributes[_CLAUDE_USAGE[key]] = value
        texts = model_text.setdefault(model_id, [])
        text = _text(content)
        if text and text not in texts:
            texts.append(text)
        if texts:
            response.output = [{"role": "assistant", "content": "\n".join(texts)}]
        for block in _blocks(content):
            if block.get("type") != "tool_use" or not (tool_id := _string(block.get("id"))):
                continue
            name = _string(block.get("name")) or "tool"
            tool = turn.child(f"tool:{tool_id}", name, "TOOL", now)
            tool.input = block.get("input")
            tool.attributes["gen_ai.tool.name"] = name
        stop_reason = message.get("stop_reason")
        if isinstance(stop_reason, str):
            response.status = "success"
            response.ended_at = max(response.started_at, now)
        if stop_reason in ("end_turn", "stop_sequence") or (
            stop_reason is None and text and not any(b.get("type") == "tool_use" for b in _blocks(content))
        ):
            turn.reply = "\n".join(texts)
            turn.ended_at = max(turn.started_at, now)
            turn.status = "success"
    if turn is not None:
        yield turn


def read_session(path: Path, source: LocalHistorySource, *, project_path: Path | None = None) -> list[DirectSpanInput]:
    """Recover prompt/reply turns and observed child operations from one transcript."""
    records: list[Record] = []
    meta: Record | None = None
    line_number = 0
    try:
        with path.open(encoding="utf-8") as stream:
            for line_number, line in enumerate(stream, 1):
                if line.strip():
                    record = json.loads(line)
                    if not isinstance(record, dict):
                        raise ValueError("expected a JSON object")
                    if source == "codex" and meta is None and record.get("type") == "session_meta":
                        meta = _object(record.get("payload"))
                        # Guardian prompts contain a copy of the parent thread's history.
                        subagent = _object(_object(meta.get("source")).get("subagent"))
                        if meta.get("thread_source") == "guardian_review" or subagent.get("other") == "guardian":
                            return []
                        cwd = _string(meta.get("cwd"))
                        if project_path is not None and (
                            cwd is None or not Path(cwd).resolve().is_relative_to(project_path)
                        ):
                            return []
                    records.append(record)
    except (ValueError, OSError) as exc:
        raise ValueError(f"{path}:{line_number}: {exc}") from exc
    if source == "codex":
        if meta is None and project_path is not None:
            return []
        meta = meta or {}
        session_id = _string(meta.get("id")) or path.stem
        cwd = _string(meta.get("cwd"))
        turns = _codex_turns(records, session_id, cwd)
    else:
        first = next((r for r in records if r.get("sessionId")), {})
        session_id = _string(first.get("sessionId")) or path.stem
        turns = _claude_turns(records, session_id, _string(first.get("cwd")))
    try:
        return [span for turn in turns for span in turn.spans()]
    except ValueError as exc:
        raise ValueError(f"{path}: {exc}") from exc
