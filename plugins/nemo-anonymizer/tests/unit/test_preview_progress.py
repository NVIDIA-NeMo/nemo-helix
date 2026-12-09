# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

import pytest
from nemo_anonymizer_plugin.functions._preview_progress import PROGRESS_IDLE_SECONDS, PreviewProgress
from nemo_anonymizer_plugin.functions.preview import LogFrame


class FakeClock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


def _progress(clock: FakeClock) -> PreviewProgress:
    return PreviewProgress({"model-1": "nvidia/lightning (nvidia-build)"}, clock=clock)


def test_no_idle_frame_before_threshold() -> None:
    clock = FakeClock()
    progress = _progress(clock)

    clock.now += PROGRESS_IDLE_SECONDS - 1

    assert progress.next_frame() is None


def test_idle_frame_reports_stage_elapsed_and_models() -> None:
    clock = FakeClock()
    progress = _progress(clock)
    clock.now += 5
    progress.record_sent(LogFrame(level="info", message="Running entity detection"))
    progress.record_sent(LogFrame(level="debug", message="prompting model"))

    clock.now += PROGRESS_IDLE_SECONDS
    frame = progress.next_frame()

    assert frame is not None
    assert frame.event == "waiting"
    assert frame.stage == "Running entity detection"
    assert frame.elapsed_seconds == 5 + int(PROGRESS_IDLE_SECONDS)
    assert frame.model_calls_completed == 0
    assert "nvidia/lightning (nvidia-build)" in frame.message


@pytest.mark.parametrize(
    ("calls", "expected"),
    [(0, "0 model calls finished"), (1, "1 model call finished"), (2, "2 model calls finished")],
)
def test_waiting_message_counts_calls_in_plain_english(calls: int, expected: str) -> None:
    clock = FakeClock()
    progress = _progress(clock)
    progress.record_sent(LogFrame(level="info", message="Running entity detection"))
    for _ in range(calls):
        progress.model_call_finished("model-1")
    progress.next_frame()

    clock.now += PROGRESS_IDLE_SECONDS
    frame = progress.next_frame()

    assert frame is not None
    assert expected in frame.message


def test_sending_a_frame_resets_idle_timer() -> None:
    clock = FakeClock()
    progress = _progress(clock)
    clock.now += PROGRESS_IDLE_SECONDS
    idle = progress.next_frame()
    assert idle is not None

    progress.record_sent(idle)

    assert progress.next_frame() is None


def test_finished_model_calls_are_reported_once_on_next_poll() -> None:
    progress = _progress(FakeClock())

    progress.model_call_finished("model-1")
    progress.model_call_finished("unknown-alias")
    frame = progress.next_frame()

    assert frame is not None
    assert frame.event == "model_call_finished"
    assert frame.model_calls_completed == 2
    assert frame.model == "unknown-alias"
    assert progress.next_frame() is None


def test_finished_model_call_uses_configured_label() -> None:
    progress = _progress(FakeClock())

    progress.model_call_finished("model-1")
    frame = progress.next_frame()

    assert frame is not None
    assert frame.model == "nvidia/lightning (nvidia-build)"


def test_stage_comes_from_running_lines_only() -> None:
    progress = _progress(FakeClock())

    stage = progress.record_sent(LogFrame(level="info", message="🔍 Running entity detection on 1 records"))
    config_dump = progress.record_sent(
        LogFrame(level="info", message="detection labels in scope: (default: 65 labels; see list)")
    )
    nested = progress.record_sent(LogFrame(level="info", message="  |-- ✏️ Running rewrite pipeline"))

    assert stage is not None
    assert stage.event == "stage_changed"
    assert stage.message == "Running entity detection on 1 records"
    assert config_dump is None
    assert nested is not None
    assert nested.stage == "Running rewrite pipeline"


def test_health_check_detail_lines_keep_the_running_stage() -> None:
    clock = FakeClock()
    progress = _progress(clock)
    progress.record_sent(LogFrame(level="info", message="🩺 Running health checks for models..."))

    detail = progress.record_sent(
        LogFrame(level="info", message="  |-- 👀 Checking 'nvidia/lightning' in provider named 'nvidia-build'...")
    )
    clock.now += PROGRESS_IDLE_SECONDS
    idle = progress.next_frame()

    assert detail is None
    assert idle is not None
    assert idle.stage == "Running health checks for models"


def test_debug_lines_never_change_stage() -> None:
    progress = _progress(FakeClock())

    assert progress.record_sent(LogFrame(level="debug", message="Running health checks")) is None


def test_entered_stage_is_carried_by_later_frames() -> None:
    clock = FakeClock()
    progress = _progress(clock)

    entered = progress.enter_stage("Preparing models")
    clock.now += PROGRESS_IDLE_SECONDS

    assert entered.event == "stage_changed"
    assert entered.message == "Preparing models"
    idle = progress.next_frame()
    assert idle is not None
    assert idle.stage == "Preparing models"
    assert idle.message == "Still preparing models."
