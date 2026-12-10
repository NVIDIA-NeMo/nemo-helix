# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Keep URL query strings out of text that is logged or saved: a signed URL keeps a credential there.

Two kinds of knowledge are used, strongest first:

* What was sent. The caller knows the URL it called and its query string, and an HTTP error
  carries the request it failed on. Those exact strings, and the long values in the query, are
  removed wherever they appear, whatever surrounds them.
* What a URL looks like. Any other ``http(s)://...?...`` in the text loses its query string. A URL
  in running text has no marked end, so the match runs to the next space, double quote or angle
  bracket; apostrophes and parentheses are valid in a URL and do not end it. This can remove a
  closing quote or bracket that follows a URL, which is the safe direction to be wrong in.
"""

import logging
import re
import traceback
from collections.abc import Iterable
from urllib.parse import parse_qsl, quote, quote_plus, urlsplit

from httpx import URL, Headers

REDACTED = "<redacted>"

# The lookahead skips a query that is already redacted, so redacting twice changes nothing.
_URL_QUERY = re.compile(rf"(https?://[^\s\"<>?]+)\?(?!{re.escape(REDACTED)})[^\s\"<>]*")

#: Response headers whose value is a URL. `Link` holds several, each in angle brackets.
_URL_HEADERS = frozenset({"location", "content-location", "link", "refresh"})
_ANY_QUERY = re.compile(rf"\?(?!{re.escape(REDACTED)})[^\s\"<>,;]*")

#: Loggers of the HTTP libraries that print a request's URL or query parameters themselves.
_HTTP_LIBRARY_LOGGERS = ("httpx", "openai._base_client")
#: Keys under which those libraries log a request's query parameters.
_QUERY_KEYS = frozenset({"params", "extra_query"})
#: A query value shorter than this is not treated as a secret of its own: removing every
#: occurrence of a value such as ``1`` would wreck the text and protect nothing.
_MIN_SECRET_VALUE_LENGTH = 8


def redact_url_queries(text: str, *, urls: Iterable[str] = (), query: str = "") -> str:
    """Return text without URL query strings.

    ``urls`` are URLs known to have been called and ``query`` a query string known to have been
    sent. They are removed as exact strings before any URL is looked for by its shape.
    """
    queries = {query, *(urlsplit(url).query for url in urls)} - {""}
    for url in urls:
        base, separator, _ = url.partition("?")
        if separator:
            text = text.replace(url, f"{base}?{REDACTED}")
    for known_query in sorted(queries, key=len, reverse=True):
        text = text.replace(known_query, REDACTED)
        for _, value in parse_qsl(known_query, keep_blank_values=True):
            if len(value) >= _MIN_SECRET_VALUE_LENGTH:
                for spelling in {value, quote(value, safe=""), quote_plus(value)}:
                    text = text.replace(spelling, REDACTED)
    return _URL_QUERY.sub(rf"\1?{REDACTED}", text)


def _error_chain(error: BaseException) -> list[BaseException]:
    """Return an error and the errors it was raised from, outermost first."""
    chain: list[BaseException] = []
    link: BaseException | None = error
    while link is not None and link not in chain:
        chain.append(link)
        link = link.__cause__ or (None if link.__suppress_context__ else link.__context__)
    return chain


def _request_urls(chain: Iterable[BaseException]) -> list[str]:
    """Return the URLs of the HTTP requests the errors in a chain failed on."""
    urls: list[str] = []
    for link in chain:
        try:
            # HTTPX and OpenAI errors carry their request. HTTPX raises when none was attached.
            request = getattr(link, "request", None)
        except RuntimeError:
            continue
        url = getattr(request, "url", None)
        if isinstance(url, (URL, str)):
            urls.append(str(url))
    return urls


def describe_error(error: BaseException, *, urls: Iterable[str] = (), query: str = "") -> str:
    """Return ``Type: message`` for an error, safe to log or to save on a row.

    The URL of the request an HTTP error failed on is taken from the error itself, so its query
    string is removed exactly, whatever characters it contains.
    """
    known_urls = [*urls, *_request_urls(_error_chain(error))]
    return redact_url_queries(f"{type(error).__name__}: {error}", urls=known_urls, query=query)


def safe_error(error: Exception, *, urls: Iterable[str] = (), query: str = "") -> Exception:
    """Return the error itself, or a `RuntimeError` without URL query strings when its chain has one.

    The whole chain is checked, since a traceback prints every link: an error raised after retries
    run out has a generic message of its own and the HTTP error, with the URL, as its cause.
    The replacement names each link. Raise it unchained (``from None``).
    """
    chain = _error_chain(error)
    known_urls = [*urls, *_request_urls(chain)]
    originals = [f"{type(link).__name__}: {link}" for link in chain]
    described = [redact_url_queries(original, urls=known_urls, query=query) for original in originals]
    if described == originals:
        return error
    return RuntimeError(" (caused by ".join(described) + ")" * (len(described) - 1))


def _redact_header_value(name: str, value: str) -> str:
    """Return a response header's value without URL query strings."""
    if name.lower() in _URL_HEADERS:
        # These hold a URL, which may be relative, so there is no scheme to recognise it by.
        return _ANY_QUERY.sub(f"?{REDACTED}", value)
    return redact_url_queries(value)


def _redact_log_argument(argument: object) -> object:
    """Return one log argument without URL query strings or query parameters."""
    if isinstance(argument, URL):
        # A parsed URL has its query as a field, so nothing has to be guessed from text.
        return f"{argument.copy_with(query=None)}?{REDACTED}" if argument.query else argument
    if isinstance(argument, str):
        return redact_url_queries(argument)
    if isinstance(argument, Headers):
        # Still `httpx.Headers`, so its own repr goes on masking authorization values.
        return Headers(
            [(name, _redact_header_value(name, value)) for name, value in argument.multi_items()],
            encoding=argument.encoding,
        )
    # Plain dicts only. Other mappings format themselves, and copying one into a dict would lose
    # whatever masking its own repr does.
    if type(argument) is dict:
        return {
            key: REDACTED if key in _QUERY_KEYS and value else _redact_log_argument(value)
            for key, value in argument.items()
        }
    return argument


class _RedactUrlQueries(logging.Filter):
    """Remove URL query strings and query parameters from a logger's lines and tracebacks."""

    def filter(self, record: logging.LogRecord) -> bool:
        if isinstance(record.args, tuple):
            record.args = tuple(_redact_log_argument(argument) for argument in record.args)
        elif type(record.args) is dict:
            # Logging unwraps a single dict argument; wrap the copy again so `%s` still formats it.
            record.args = (_redact_log_argument(record.args),)
        if record.exc_info and record.exc_info[1] is not None:
            # A traceback prints each error's message, and an HTTP error names its full URL. The
            # formatted text replaces the exception, so no handler formats the original again.
            error = record.exc_info[1]
            formatted = "".join(traceback.format_exception(*record.exc_info)).rstrip("\n")
            record.exc_text = redact_url_queries(formatted, urls=_request_urls(_error_chain(error)))
            record.exc_info = None
        return True


_LOG_FILTER = _RedactUrlQueries()


def redact_url_queries_in_http_logs(*loggers: logging.Logger) -> None:
    """Keep URL query strings out of the HTTP libraries' own logs, from now on and for the whole process.

    HTTPX logs every request URL at INFO, and the OpenAI client logs request options, URLs and
    failed requests' tracebacks at DEBUG. Call this before the first request to a URL that has a
    query string. ``loggers`` are further loggers to cover. Calling it again does nothing.
    """
    for http_logger in (*(logging.getLogger(name) for name in _HTTP_LIBRARY_LOGGERS), *loggers):
        http_logger.addFilter(_LOG_FILTER)
