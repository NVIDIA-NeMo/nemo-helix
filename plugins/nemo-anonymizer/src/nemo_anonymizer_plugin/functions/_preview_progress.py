# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Progress frames for a preview whose model calls run long between log lines."""

from __future__ import annotations

import re
import threading
import time
from collections.abc import Callable
from contextvars import ContextVar

from data_designer.engine.models.usage_events import TokenUsageEvent, subscribe_token_usage
from nemo_anonymizer_plugin.functions.preview import LogFrame, ProgressEvent, ProgressFrame
from pydantic import BaseModel

PROGRESS_IDLE_SECONDS = 15.0
PROGRESS_POLL_SECONDS = 1.0
PREPARING_MODELS_STAGE = "Preparing models"
_STAGE_LINE = re.compile(r"^[\s|\-]*[^\w\s]*\s*((?:Running|Checking)\b.*)$", re.DOTALL)

ModelCallCallback = Callable[[str], None]
request_model_call_cvar = ContextVar[ModelCallCallback | None]("request_model_call_cvar", default=None)

_listener_lock = threading.Lock()
_listener_attached = False


def attach_model_call_listener() -> None:
    global _listener_attached
    with _listener_lock:
        if not _listener_attached:
            subscribe_token_usage(_on_token_usage)
            _listener_attached = True


def _on_token_usage(event: TokenUsageEvent) -> None:
    callback = request_model_call_cvar.get()
    if callback:
        callback(event.model_alias)


class PreviewProgress:
    def __init__(self, model_labels: dict[str, str], *, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        self._model_labels = model_labels
        self._started_at = clock()
        self._last_sent_at = self._started_at
        self._stage: str | None = None
        self._model_calls_completed = 0
        self._unreported_model_label: str | None = None
        self._lock = threading.Lock()

    def record_sent(self, frame: BaseModel) -> ProgressFrame | None:
        with self._lock:
            self._last_sent_at = self._clock()
            if not isinstance(frame, LogFrame) or frame.level == "debug":
                return None
            match = _STAGE_LINE.match(frame.message)
            if match is None:
                return None
            return self._enter_stage(match.group(1).rstrip(". "))

    def enter_stage(self, stage: str) -> ProgressFrame:
        with self._lock:
            return self._enter_stage(stage)

    def _enter_stage(self, stage: str) -> ProgressFrame:
        self._stage = stage
        return self._frame(event="stage_changed", model=None, message=stage)

    def model_call_finished(self, model_alias: str) -> None:
        with self._lock:
            self._model_calls_completed += 1
            self._unreported_model_label = self._model_labels.get(model_alias, model_alias)

    def unreported_model_call_frame(self) -> ProgressFrame | None:
        with self._lock:
            return self._take_model_call_frame()

    def next_frame(self) -> ProgressFrame | None:
        with self._lock:
            model_call_frame = self._take_model_call_frame()
            if model_call_frame is not None:
                return model_call_frame
            if self._clock() - self._last_sent_at < PROGRESS_IDLE_SECONDS:
                return None
            return self._frame(event="waiting", model=None, message=self._waiting_message())

    def _take_model_call_frame(self) -> ProgressFrame | None:
        label = self._unreported_model_label
        if label is None:
            return None
        self._unreported_model_label = None
        return self._frame(
            event="model_call_finished",
            model=label,
            message=f"Model call {self._model_calls_completed} finished ({label}).",
        )

    def _waiting_message(self) -> str:
        if self._stage is None or self._stage == PREPARING_MODELS_STAGE:
            return "Still preparing models."
        models = ", ".join(sorted(set(self._model_labels.values()))) or "the model"
        count = self._model_calls_completed
        noun = "call" if count == 1 else "calls"
        return f"Waiting for a response from {models}. {count} model {noun} finished so far."

    def _frame(self, *, event: ProgressEvent, model: str | None, message: str) -> ProgressFrame:
        return ProgressFrame(
            event=event,
            stage=self._stage,
            model=model,
            elapsed_seconds=int(self._clock() - self._started_at),
            model_calls_completed=self._model_calls_completed,
            message=message,
        )
