# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import importlib.util
from pathlib import Path

_SPEC = importlib.util.spec_from_file_location("ipynb_to_mdx", Path(__file__).with_name("ipynb-to-mdx.py"))
assert _SPEC and _SPEC.loader
ipynb_to_mdx = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(ipynb_to_mdx)


def test_comments_become_mdx_and_the_h1_after_them_is_dropped() -> None:
    body = (
        "<!-- Temporarily disabled in E2E. -->\n"
        "# Page Title\n\n"
        "Text <!-- inline --> here.\n\n"
        "```html\n<!-- kept in code -->\n```\n"
    )

    assert ipynb_to_mdx.postprocess_body(body) == (
        "{/* Temporarily disabled in E2E. */}\n"
        "Text {/* inline */} here.\n\n"
        "```html\n<!-- kept in code -->\n```\n"
    )
    assert ipynb_to_mdx.postprocess_body("# Title\n\nBody\n") == "Body\n"
