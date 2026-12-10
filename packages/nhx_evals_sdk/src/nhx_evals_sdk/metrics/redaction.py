# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Keep URL query strings out of text that is logged or saved: a signed URL keeps a credential there."""

import logging
import re
from collections.abc import Mapping

from httpx import URL

REDACTED = "<redacted>"

# Only a query string that follows a URL: a bare `?` in an echoed answer or label is left as it is.
# A URL in running text has no marked end, so it runs to the next space, quote or angle bracket.
# Parentheses are valid in a path and a query, so they do not end it: stopping at one would leave
# the rest of a signature in place.
_URL_QUERY = re.compile(r"(https?://[^\s'\"<>?]+)\?[^\s'\"<>]*")

#: Loggers of the HTTP libraries that print a request's URL or query parameters themselves.
_HTTP_LIBRARY_LOGGERS = ("httpx", "openai._base_client")
#: Keys under which those libraries log a request's query parameters.
_QUERY_KEYS = frozenset({"params", "extra_query"})


def redact_url_queries(text: str) -> str:
    """Return text with the query string of every URL in it replaced, since a signed URL keeps a credential there."""
    return _URL_QUERY.sub(rf"\1?{REDACTED}", text)


def _redact_log_argument(argument: object) -> object:
    """Return one log argument without URL query strings or query parameters."""
    if isinstance(argument, URL):
        # A parsed URL has its query as a field, so nothing has to be guessed from text.
        return f"{argument.copy_with(query=None)}?{REDACTED}" if argument.query else argument
    if isinstance(argument, str):
        return redact_url_queries(argument)
    if isinstance(argument, Mapping):
        return {
            key: REDACTED if key in _QUERY_KEYS and value else _redact_log_argument(value)
            for key, value in argument.items()
        }
    return argument


class _RedactUrlQueries(logging.Filter):
    """Remove URL query strings and query parameters from an HTTP library's own log lines."""

    def filter(self, record: logging.LogRecord) -> bool:
        if isinstance(record.args, tuple):
            record.args = tuple(_redact_log_argument(argument) for argument in record.args)
        elif isinstance(record.args, Mapping):
            # Logging unwraps a single mapping argument; wrap the copy again so `%s` still formats it.
            record.args = (_redact_log_argument(record.args),)
        return True


_LOG_FILTER = _RedactUrlQueries()


def redact_url_queries_in_http_logs() -> None:
    """Keep URL query strings out of the HTTP libraries' own logs, from now on and for the whole process.

    HTTPX logs every request URL at INFO, and the OpenAI client logs request options and URLs at
    DEBUG. Call this before the first request to a URL that has a query string. Calling it again
    does nothing.
    """
    for name in _HTTP_LIBRARY_LOGGERS:
        logging.getLogger(name).addFilter(_LOG_FILTER)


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
