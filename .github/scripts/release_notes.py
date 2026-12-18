# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Keep generated GitHub release notes within the release body length limit."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

# GitHub rejects a release whose body exceeds 125,000 characters.
GITHUB_RELEASE_BODY_LIMIT = 125_000
TRUNCATION_NOTICE = "\n\n---\n\nRelease notes were shortened to fit GitHub's release body limit."


class ReleaseNotesError(Exception):
    """Raised when release notes cannot be fitted within the requested limit."""


def truncate_release_notes(
    body: str,
    max_length: int = GITHUB_RELEASE_BODY_LIMIT,
    *,
    compare_url: str | None = None,
) -> str:
    """Return *body*, shortened at a line boundary when it exceeds *max_length*.

    The truncation notice and optional compare link are included in the limit,
    so the result is always at most *max_length* characters.
    """
    if max_length <= 0:
        raise ReleaseNotesError("max_length must be positive")
    if len(body) <= max_length:
        return body

    notice = TRUNCATION_NOTICE
    if compare_url:
        notice += f" See the [full list of changes]({compare_url})."
    if len(notice) >= max_length:
        raise ReleaseNotesError(f"max_length {max_length} cannot hold the truncation notice ({len(notice)} characters)")

    budget = max_length - len(notice)
    head = body[:budget]
    # Prefer a complete line so Markdown links and list items are not cut in half.
    line_end = head.rfind("\n")
    if line_end > budget // 2:
        head = head[:line_end]
    return head.rstrip() + notice


def write_release_notes(
    source: Path,
    destination: Path,
    *,
    max_length: int = GITHUB_RELEASE_BODY_LIMIT,
    compare_url: str | None = None,
) -> bool:
    """Read notes from *source*, truncate them if needed, and write *destination*.

    Returns whether truncation occurred.
    """
    body = source.read_text(encoding="utf-8")
    shortened = truncate_release_notes(body, max_length=max_length, compare_url=compare_url)
    destination.write_text(shortened, encoding="utf-8")
    return shortened != body


def parse_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--input", required=True, type=Path, help="Generated release notes to read.")
    parser.add_argument("--output", required=True, type=Path, help="File to write the fitted notes to.")
    parser.add_argument(
        "--max-length",
        type=int,
        default=GITHUB_RELEASE_BODY_LIMIT,
        help="Maximum length of the release body (default: GitHub's 125,000-character limit).",
    )
    parser.add_argument("--compare-url", default=None, help="Link appended to the truncation notice.")
    return parser.parse_args(argv)


def main(argv: list[str]) -> int:
    args = parse_args(argv)
    try:
        truncated = write_release_notes(
            args.input,
            args.output,
            max_length=args.max_length,
            compare_url=args.compare_url,
        )
    except (OSError, ReleaseNotesError) as error:
        print(error, file=sys.stderr)
        return 1
    if truncated:
        print(f"Truncated release notes to {args.max_length} characters.", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
