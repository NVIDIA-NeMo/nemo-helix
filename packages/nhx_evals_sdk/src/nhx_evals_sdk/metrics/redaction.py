# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Keep URL query strings out of text that is logged or saved: a signed URL keeps a credential there."""

import re

# Only a query string that follows a URL: a bare `?` in an echoed answer or label is left as it is.
_URL_QUERY = re.compile(r"(https?://[^\s'\"<>)?]+)\?[^\s'\"<>)]*")


def redact_url_queries(text: str) -> str:
    """Return text with the query string of every URL in it replaced, since a signed URL keeps a credential there."""
    return _URL_QUERY.sub(r"\1?<redacted>", text)


def _error_chain(error: BaseException) -> list[BaseException]:
    """Return an error and the errors it was raised from, outermost first."""
    chain: list[BaseException] = []
    link: BaseException | None = error
    while link is not None and link not in chain:
        chain.append(link)
        link = link.__cause__ or (None if link.__suppress_context__ else link.__context__)
    return chain


def without_url_queries(error: Exception) -> Exception:
    """Return the error itself, or a `RuntimeError` without URL query strings when its chain has one.

    The whole chain is checked, since a traceback prints every link: an error raised after retries
    run out has a generic message of its own and the HTTP error, with the URL, as its cause.
    The replacement names each link and is raised unchained.
    """
    chain = _error_chain(error)
    texts = [str(link) for link in chain]
    if all(redact_url_queries(text) == text for text in texts):
        return error
    described = [f"{type(link).__name__}: {redact_url_queries(text)}" for link, text in zip(chain, texts, strict=True)]
    return RuntimeError(" (caused by ".join(described) + ")" * (len(described) - 1))
