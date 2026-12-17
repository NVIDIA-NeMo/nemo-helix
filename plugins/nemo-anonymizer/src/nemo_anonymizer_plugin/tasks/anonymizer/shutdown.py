# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import logging
import signal
import sys
from types import FrameType

logger = logging.getLogger(__name__)


def configure_shutdown_handling() -> None:
    signal.signal(signal.SIGTERM, _shutdown_handler)


def _shutdown_handler(signum: int, frame: FrameType | None) -> None:
    logger.warning(f"Received shutdown signal ({signum}). Shutting down gracefully.")
    sys.exit(128 + signum)
