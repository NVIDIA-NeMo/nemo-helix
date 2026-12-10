# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""The SSE decoder and the typed binary stream ``nemo chat`` consumes."""

from __future__ import annotations

import json
from collections.abc import Mapping
from contextlib import contextmanager
from unittest.mock import MagicMock

import click
import httpx
import pytest
from nemo_helix_ext.cli import chat_tui
from nemo_helix_ext.cli.chat_tui import (
    ServerSentEvent,
    SSEDecoder,
    _iter_stream_deltas,
    _stream_response,
)
from nemo_helix_plugin.client.response import NemoBinaryResponse
from rich.console import Console


def _decode(*chunks: bytes) -> list[ServerSentEvent]:
    return list(SSEDecoder().iter_bytes(iter(chunks)))


def test_decoder_dispatches_on_blank_line_and_joins_multiline_data() -> None:
    events = _decode(b"event: ping\ndata: one\ndata: two\n\ndata: three\n\n")

    assert events == [
        ServerSentEvent(event="ping", data="one\ntwo"),
        ServerSentEvent(event=None, data="three"),
    ]


def test_decoder_handles_lines_split_across_chunks_and_crlf() -> None:
    events = _decode(b"data: hel", b"lo\r\n\r", b"\ndata: wor", b"ld\r\n\r\n")

    assert events == [ServerSentEvent(data="hello"), ServerSentEvent(data="world")]


def test_decoder_ignores_comments_and_strips_one_leading_space() -> None:
    events = _decode(b": keep-alive\ndata:  two spaces\n\n")

    assert events == [ServerSentEvent(data=" two spaces")]


def test_decoder_flushes_a_trailing_event_without_final_blank_line() -> None:
    assert _decode(b"data: [DONE]") == [ServerSentEvent(data="[DONE]")]


def _binary_response(body: bytes) -> NemoBinaryResponse:
    @contextmanager
    def stream_ctx():
        yield httpx.Response(200, stream=httpx.ByteStream(body), request=httpx.Request("POST", "http://test"))

    return NemoBinaryResponse(stream_ctx(), MagicMock())


def test_iter_stream_deltas_reads_a_typed_binary_response() -> None:
    body = b'data: {"choices": [{"delta": {"content": "hi"}}]}\n\ndata: [DONE]\n\n'

    deltas = list(_iter_stream_deltas(_binary_response(body)))

    assert deltas == [{"choices": [{"delta": {"content": "hi"}}]}]


def test_iter_stream_deltas_surfaces_error_events() -> None:
    body = b'event: error\ndata: {"detail": "upstream exploded"}\n\n'

    with pytest.raises(click.ClickException, match="upstream exploded"):
        list(_iter_stream_deltas(_binary_response(body)))


def _sse(*deltas: Mapping[str, object]) -> bytes:
    frames = [f"data: {json.dumps({'choices': [{'delta': delta}]})}\n\n" for delta in deltas]
    return "".join([*frames, "data: [DONE]\n\n"]).encode()


def _recording_console(monkeypatch: pytest.MonkeyPatch) -> Console:
    console = Console(record=True, width=100, force_terminal=False)
    monkeypatch.setattr(chat_tui, "console", console)
    return console


def test_stream_response_shows_agent_tool_progress(monkeypatch: pytest.MonkeyPatch) -> None:
    console = _recording_console(monkeypatch)
    sub = {"agent": "researcher", "agent_id": "run-1"}
    body = _sse(
        {"nemo_progress": {"id": "t1", "name": "task", "status": "running"}},
        {"nemo_reasoning": {"text": "Plan.\nSearch first.", **sub}},
        {"nemo_progress": {"id": "t2", "name": "lookup", "status": "running", **sub}},
        {"nemo_progress": {"id": "t2", "name": "lookup", "status": "failed", "result": "kaboom\ntrace", **sub}},
        {"nemo_progress": {"id": "t1", "name": "task", "status": "succeeded", "duration_ms": 65_400}},
        {"content": "Found it."},
    )

    assert _stream_response(_binary_response(body)) == ("Found it.", "")
    output = console.export_text()
    assert "✓ task · 1m 5s" in output
    assert "✗ researcher › lookup · kaboom" in output
    assert "💭 researcher: Search first." in output
    assert "trace" not in output
    assert "Found it." in output


def test_stream_response_keeps_only_recent_progress_lines(monkeypatch: pytest.MonkeyPatch) -> None:
    console = _recording_console(monkeypatch)
    body = _sse(
        *({"nemo_progress": {"id": f"t{i}", "name": f"tool{i}", "status": "succeeded"}} for i in range(10)),
        {"content": "done"},
    )

    _stream_response(_binary_response(body))

    output = console.export_text()
    assert "… 2 earlier tool calls" in output
    assert "tool1\n" not in output
    assert "tool9" in output


def test_stream_response_keeps_reasoning_content_for_thinking(monkeypatch: pytest.MonkeyPatch) -> None:
    _recording_console(monkeypatch)
    body = _sse(
        {"reasoning_content": "Weighing "}, {"reasoning_content": "options."}, {"content": "<think>tag</think>Answer."}
    )

    assert _stream_response(_binary_response(body)) == ("Answer.", "Weighing options.\n\ntag")
