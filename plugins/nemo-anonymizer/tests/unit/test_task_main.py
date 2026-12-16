# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

import signal

import pytest
from nemo_anonymizer_plugin.tasks.anonymizer import shutdown


def test_sigterm_handler_exits_nonzero() -> None:
    with pytest.raises(SystemExit) as exc_info:
        shutdown._shutdown_handler(signal.SIGTERM, None)

    assert exc_info.value.code == 128 + signal.SIGTERM
