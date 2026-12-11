# SPDX-FileCopyrightText: Copyright (c) 2026, NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Fabric-native MCP boundary for NeMo Studio Assistant tools."""

import logging
import sys

from fastmcp import FastMCP
from nemo_studio_assistant.register import (
    APPROVAL_MODE_CHAT,
    approval_mode,
    ask_user_question,
    check_status,
    deploy_guardrail,
    job_progress,
    nemo_api,
    search_docs,
    select_agent,
    select_dataset_file,
    select_eval_config,
    select_model,
    studio_link,
)

STUDIO_TOOLS = (
    deploy_guardrail,
    nemo_api,
    check_status,
    select_agent,
    select_model,
    select_dataset_file,
    select_eval_config,
    job_progress,
    studio_link,
    ask_user_question,
    search_docs,
)

# Terminal tools need no Studio session: no pickers, progress cards, or Studio links.
TERMINAL_TOOLS = (
    deploy_guardrail,
    nemo_api,
    check_status,
    search_docs,
)


def create_server() -> FastMCP:
    server = FastMCP("NeMo Studio Assistant")
    tools = TERMINAL_TOOLS if approval_mode() == APPROVAL_MODE_CHAT else STUDIO_TOOLS
    for tool in tools:
        server.tool(tool)
    return server


def _configure_stderr_logging() -> None:
    """Send this package's INFO logs, including terminal confirmation outcomes, to stderr.

    Stdout carries the MCP protocol, so logs never go there.
    """
    handler = logging.StreamHandler(sys.stderr)
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
    package_logger = logging.getLogger("nemo_studio_assistant")
    package_logger.addHandler(handler)
    package_logger.setLevel(logging.INFO)
    package_logger.propagate = False


def main() -> None:
    _configure_stderr_logging()
    create_server().run(transport="stdio")


if __name__ == "__main__":
    main()
