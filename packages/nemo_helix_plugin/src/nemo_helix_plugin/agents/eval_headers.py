# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Request headers a dataset eval sends with each row, so the agent's own trace is tagged for that row.

The Fabric agent server reads them and adds the eval's identity to the trace it exports, but only when that trace
goes to the eval's workspace. Requests without them, and every non-eval request, are untouched.

Values travel percent-encoded (:func:`encode_eval_header`): a row id can hold any text, and HTTP header values
must be ASCII.
"""

from urllib.parse import quote, unquote

EVAL_SESSION_HEADER = "X-Nemo-Eval-Session"
"""The row's eval session id, ``<run id>:<trial id>``; stamped on the trace as ``nemo.eval.session_id``."""

EVALUATION_HEADER = "X-Nemo-Evaluation"
"""Name of the Evaluation the run publishes to."""

EVAL_TEST_CASE_HEADER = "X-Nemo-Eval-Test-Case"
"""The row's test case name, shared by repeats of the same row."""

EVAL_WORKSPACE_HEADER = "X-Nemo-Eval-Workspace"
"""Workspace the Evaluation lives in."""

EVAL_HEADERS = (EVAL_SESSION_HEADER, EVALUATION_HEADER, EVAL_TEST_CASE_HEADER, EVAL_WORKSPACE_HEADER)


def encode_eval_header(value: str) -> str:
    """Percent-encode ``value`` as UTF-8, so any text, whitespace included, travels as an ASCII header value."""
    return quote(value, safe="")


def decode_eval_header(value: str) -> str:
    """Reverse :func:`encode_eval_header`."""
    return unquote(value)
