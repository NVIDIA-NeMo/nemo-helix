# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""SPA-aware static file serving for the Studio UI."""

import base64
import hashlib
import json
import logging
import os
import re
from collections.abc import Iterable, Mapping
from pathlib import Path
from urllib.parse import urlparse

from starlette.responses import JSONResponse, Response
from starlette.staticfiles import PathLike, StaticFiles
from starlette.types import Scope

logger = logging.getLogger(__name__)

# id of the <script type="application/json"> element that carries the UI's
# runtime config. The UI reads it in web/packages/runtime-config (@nemo/runtime-config).
RUNTIME_CONFIG_ELEMENT_ID = "studio-runtime-config"

# The app's entry page, the only page that runs the app and so the only one
# that gets the runtime config. Other HTML in the build output (such as the
# bundle visualizer's stats.html) is served as built.
APP_ENTRY_PAGE = "index.html"

# Served at <mount>/version.json: the build the server is serving, so a tab
# left open across an upgrade can tell. SPAStaticFiles answers it itself, so it
# is not an API route and stays out of the OpenAPI spec; /studio is already
# exempt from auth.
VERSION_PAGE = "version.json"

# Runtime config settings: the build the page loaded (added here, from the
# build itself) and the platform's code revision (see env_mappings.py).
BUILD_ID_SETTING = "VITE_BUILD_ID"
VERSION_SHA_SETTING = "VITE_VERSION_SHA"

# A <meta charset> right at the top of <head>. It stays first: browsers only honor it
# within the page's first 1024 bytes, and the config block can be larger than that.
_LEADING_META_CHARSET_PATTERN = re.compile(r"\s*<meta\s+charset=[^>]*>", re.IGNORECASE)
# Where the runtime config block goes: just after the first opening <head>, <html>
# or doctype, checked in that order, so it precedes every script but never the doctype.
_LEADING_TAG_PATTERNS = tuple(
    re.compile(pattern, re.IGNORECASE) for pattern in (r"<head(\s[^>]*)?>", r"<html(\s[^>]*)?>", r"<!doctype[^>]*>")
)

# Finds inline <script type="importmap">…</script> blocks so their content
# hash can be authorized in script-src without weakening the policy with
# 'unsafe-inline'. The DOTALL flag lets . span newlines; non-greedy capture
# avoids merging multiple script tags.
_INLINE_IMPORTMAP_PATTERN = re.compile(
    r'<script\s+type=["\']importmap["\']\s*>(.*?)</script>',
    re.DOTALL,
)

# Vite content-hashes every file it emits under assets/, and the vendor build
# content-hashes the shared bundles under vendor/ that the import map points
# at, so a URL in either directory always names the same bytes and the browser
# may keep it for a year without asking.
HASHED_BUILD_DIRS = ("assets/", "vendor/")
IMMUTABLE_CACHE_CONTROL = "public, max-age=31536000, immutable"

# Every other file keeps its URL across builds (index.html, favicon.svg,
# LICENSES.txt, ...), so the browser must check it on each use. The ETag and
# Last-Modified headers that StaticFiles sends make that check a cheap 304
# when nothing changed.
REVALIDATE_CACHE_CONTROL = "no-cache"

# version.json must reflect the build being served right now, so neither the
# browser nor any cache in between may keep a copy.
NO_STORE_CACHE_CONTROL = "no-store"


def cache_control_for(rel_path: str) -> str:
    """Cache-Control for the build output file at *rel_path* (relative, / separators).

    Only the content-hashed assets/ and vendor/ output is immutable. HTML never
    is, because the build never fingerprints it, and nothing else is either.
    """
    if rel_path.startswith(HASHED_BUILD_DIRS) and not rel_path.endswith(".html"):
        return IMMUTABLE_CACHE_CONTROL
    return REVALIDATE_CACHE_CONTROL


def _origin(url: str) -> str | None:
    """scheme://host[:port] of an absolute http(s) URL; None for empty/relative values."""
    parsed = urlparse(url)
    if parsed.scheme in ("http", "https") and parsed.netloc:
        return f"{parsed.scheme}://{parsed.netloc}"
    return None


def _origins(urls: Iterable[str]) -> list[str]:
    """Unique origins of the absolute URLs in *urls*, preserving order."""
    result: list[str] = []
    for url in urls:
        origin = _origin(url)
        if origin is not None and origin not in result:
            result.append(origin)
    return result


def build_csp(
    connect_src_urls: Iterable[str] = (),
    frame_src_urls: Iterable[str] = (),
    script_src_urls: Iterable[str] = (),
) -> str:
    """Content-Security-Policy for the Studio UI, built from configured endpoints.

    script-src 'self' plus per-content SHA-256 hashes (appended at startup):
      Covers Studio JS chunks and plugin bundles (/plugin-ui/…) plus the inline
      <script type="importmap"> block that wires plugin bundles to their shared
      React vendor copy. Hashes are computed from the served HTML so the policy
      stays tight without relying on 'unsafe-inline'.

    Each configured absolute URL contributes its origin (scheme://host[:port])
    to the named directive so cross-origin deployments work: the OIDC issuer in
    connect-src (token endpoint fetches) and frame-src (silent-renew iframe), a
    cross-origin platform base URL in connect-src (API/plugin-manifest fetches)
    and script-src (dynamic import() of plugin bundles). Empty or relative URLs
    contribute nothing; with no arguments the policy is fully same-origin.
    """
    connect_src = " ".join(["'self'", *_origins(connect_src_urls)])
    script_src = " ".join(["'self'", *_origins(script_src_urls)])
    frame_origins = _origins(frame_src_urls)
    frame_src = " ".join(["'self'", *frame_origins]) if frame_origins else "'none'"
    return (
        "default-src 'self'; "
        f"script-src {script_src}; "
        "style-src 'self' 'unsafe-inline' https://webassets.nvidia.com; "
        "font-src 'self' https://webassets.nvidia.com https://brand-assets.cne.ngc.nvidia.com data:; "
        "img-src 'self' data: blob: https:; "
        f"connect-src {connect_src}; "
        f"frame-src {frame_src}; "
        "frame-ancestors 'none'; "
        "object-src 'none'; "
        "base-uri 'self'; "
        "form-action 'self'"
    )


# Same-origin default (standard NHX deployment behind a single ingress).
DEFAULT_CSP = build_csp()


def render_runtime_config(settings: Mapping[str, str]) -> str:
    """The <script type="application/json"> element carrying *settings* to the UI.

    A JSON data block is never executed, so it needs no script-src allowance
    in the CSP. `<`, `>` and `&` are written as JSON unicode escapes so a value
    can't close the element or open a comment; `JSON.parse` restores them.
    """
    payload = (
        json.dumps(dict(settings), sort_keys=True, separators=(",", ":"))
        .replace("<", "\\u003c")
        .replace(">", "\\u003e")
        .replace("&", "\\u0026")
    )
    return f'<script type="application/json" id="{RUNTIME_CONFIG_ELEMENT_ID}">{payload}</script>'


def inject_runtime_config(html: str, settings: Mapping[str, str]) -> str:
    """Insert the runtime config element at the top of *html*'s <head>.

    It goes ahead of every script, so code can read it however the page loads
    that code, even from a classic or async script. Only a leading
    <meta charset> stays in front of it. Without a <head>, it goes right after
    the opening <html> or the doctype, whichever comes first in that order;
    otherwise at the start of the document.
    """
    element = render_runtime_config(settings)
    for pattern in _LEADING_TAG_PATTERNS:
        match = pattern.search(html)
        if match is not None:
            position = match.end()
            if pattern is _LEADING_TAG_PATTERNS[0]:
                charset = _LEADING_META_CHARSET_PATTERN.match(html, position)
                if charset is not None:
                    position = charset.end()
            return html[:position] + element + html[position:]
    return element + html


def compute_build_id(entry_page: bytes) -> str:
    """Identify a Studio build by a hash of its index.html as built.

    Vite names every JS and CSS file after a hash of its content, which takes
    in the names of the files it imports, and index.html references the entry
    files and the content-hashed vendor bundles by those names. So this changes
    whenever any bundled file does, and only then. Hash the page before the
    runtime config is written in, so a configuration change alone is not a new
    build.
    """
    return hashlib.sha256(entry_page).hexdigest()[:16]


def _sha256_script_source(content: str) -> str:
    """CSP script-src token for an inline script's exact content.

    The browser hashes the verbatim text between <script>…</script>,
    including whitespace, so callers must pass the unmodified inner text.
    """
    digest = hashlib.sha256(content.encode("utf-8")).digest()
    return f"'sha256-{base64.b64encode(digest).decode('ascii')}'"


def _augment_csp_for_inline_scripts(csp: str, html: str) -> str:
    """Add sha256 sources to script-src for each inline import-map script."""
    hashes = [_sha256_script_source(match.group(1)) for match in _INLINE_IMPORTMAP_PATTERN.finditer(html)]
    if not hashes:
        return csp
    # Inject the hashes into the script-src directive. Preserve the rest of
    # the policy verbatim so any other directive tweaks survive.
    addition = " " + " ".join(hashes)
    replaced, count = re.subn(
        r"(script-src[^;]*)",
        lambda m: m.group(1) + addition,
        csp,
        count=1,
    )
    return replaced if count else csp + "; script-src 'self'" + addition


class SPAStaticFiles(StaticFiles):
    """
    Static files handler with SPA (Single Page Application) support.

    This handler serves static files from the Vite build output and implements
    SPA routing by falling back to index.html for routes that don't match
    existing files. This enables client-side routing to work correctly.

    Features:
    - Serves static assets (JS, CSS, images, etc.) directly
    - Falls back to index.html for non-file routes (SPA routing)
    - Handles .html extension stripping for clean URLs
    - Writes the UI's runtime config into its index.html (once, at startup)
    - Attaches Content-Security-Policy header to HTML responses
    - Sets Cache-Control per file: a year (immutable) for content-hashed
      assets/ and vendor/, no-cache (revalidate) for HTML and everything else
    - Serves version.json naming the build, so open tabs can detect an upgrade
    """

    def __init__(
        self,
        *args,
        runtime_config: Mapping[str, str] | None = None,
        csp_header: str | None = DEFAULT_CSP,
        **kwargs,
    ):
        """Initialize SPA static files handler.

        Args:
            runtime_config: Settings the UI reads at runtime, keyed by Vite env var
                            name. Written into the app's index.html as a JSON block
                            once at startup; every other file is served as built.
                            When None, index.html is served as built too.
            csp_header: Content-Security-Policy header value to attach to HTML responses.
                        Pass None to disable CSP (not recommended in production).
                        Defaults to DEFAULT_CSP.
        """
        super().__init__(*args, **kwargs)
        self._runtime_config = dict(runtime_config) if runtime_config is not None else None
        self._csp_header = csp_header
        # Identifies the build being served; None when there is no entry page
        self._build_id = self._read_build_id()
        # The entry page with the runtime config written in (path -> content)
        self._processed_cache: dict[str, str] = {}
        self._preprocess_files()
        # After preprocessing, derive per-response CSPs that authorize the
        # HTML's inline <script type="importmap"> blocks via SHA-256 hashes.
        self._csp_by_path: dict[str, str] = {}
        if self._csp_header:
            self._csp_by_path = self._compute_csp_by_path()

    def _compute_csp_by_path(self) -> dict[str, str]:
        """Map each HTML file to a CSP that authorizes its inline scripts.

        Uses the preprocessed cache when available, so hashes cover the page
        exactly as served, and falls back to reading the file from disk.
        """
        assert self._csp_header is not None
        result: dict[str, str] = {}
        directory = Path(str(self.directory))
        for html_path in directory.glob("**/*.html"):
            rel = str(html_path.relative_to(directory))
            content = self._processed_cache.get(rel)
            if content is None:
                try:
                    content = html_path.read_text(encoding="utf-8")
                except Exception:
                    continue
            augmented = _augment_csp_for_inline_scripts(self._csp_header, content)
            if augmented != self._csp_header:
                result[rel] = augmented
        return result

    def _read_build_id(self) -> str | None:
        """Hash the entry page as built, or None when it cannot be read."""
        entry_page = Path(str(self.directory)) / APP_ENTRY_PAGE
        try:
            return compute_build_id(entry_page.read_bytes())
        except OSError:
            return None

    def _preprocess_files(self) -> None:
        """Write the runtime config into the app's entry page, once at startup."""
        if self._runtime_config is None:
            logger.debug("No runtime config provided; serving HTML as built")
            return

        entry_page = Path(str(self.directory)) / APP_ENTRY_PAGE
        if not entry_page.is_file():
            logger.warning(f"Studio UI entry page does not exist: {entry_page}")
            return
        try:
            content = entry_page.read_text(encoding="utf-8")
        except Exception as e:
            logger.warning(f"Failed to read {entry_page}: {e}")
            return
        settings = dict(self._runtime_config)
        if self._build_id is not None:
            settings[BUILD_ID_SETTING] = self._build_id
        self._processed_cache[APP_ENTRY_PAGE] = inject_runtime_config(content, settings)
        logger.info(f"Wrote Studio UI runtime config into {APP_ENTRY_PAGE}")

    def _version_response(self) -> Response:
        """The build being served, for open tabs to compare with the one they loaded."""
        headers = {"Cache-Control": NO_STORE_CACHE_CONTROL}
        if self._build_id is None:
            return Response(status_code=404, headers=headers)
        revision = (self._runtime_config or {}).get(VERSION_SHA_SETTING, "")
        return JSONResponse({"build": self._build_id, "revision": revision}, headers=headers)

    def _with_csp(self, response: Response, rel_path: str | None = None) -> Response:
        """Attach the CSP header to an HTML response if CSP is configured.

        When *rel_path* names an HTML file whose inline scripts were hashed
        at startup, attach the per-path augmented policy instead of the
        base one so script-src authorizes those inline scripts.
        """
        if self._csp_header:
            csp = self._csp_by_path.get(rel_path, self._csp_header) if rel_path else self._csp_header
            response.headers["Content-Security-Policy"] = csp
        return response

    def file_response(
        self,
        full_path: PathLike,
        stat_result: os.stat_result,
        scope: Scope,
        status_code: int = 200,
    ) -> Response:
        """Serve a file from disk with the Cache-Control its build path calls for.

        StaticFiles routes every on-disk file through here and may return a
        304 Not Modified instead, so revalidations carry the header too.
        """
        response = super().file_response(full_path, stat_result, scope, status_code)
        response.headers["Cache-Control"] = cache_control_for(self._build_path(full_path))
        return response

    def _build_path(self, full_path: PathLike) -> str:
        """*full_path* relative to the build output directory, with / separators."""
        root = os.path.realpath(str(self.directory))
        return Path(os.path.relpath(os.path.realpath(full_path), root)).as_posix()

    @staticmethod
    def _accepts_html(scope: Scope) -> bool:
        """True for browser navigations (Accept includes text/html); asset fetches send */*."""
        headers = dict(scope.get("headers") or [])
        accept = headers.get(b"accept", b"").decode("latin-1", errors="ignore")
        return "text/html" in accept

    async def get_response(self, path: str, scope: Scope) -> Response:
        """
        Override to implement SPA fallback routing and runtime config.

        0. version.json answers with the build being served
        1. Try to serve the requested file directly
        2. If not found and path doesn't have an extension, try adding .html
        3. If still not found, serve index.html for client-side routing
        4. index.html is served with the runtime config written in
        """
        # Normalize path for cache lookup
        rel_path = path.lstrip("/")

        if rel_path == VERSION_PAGE and scope["method"] in ("GET", "HEAD"):
            return self._version_response()

        # Try the original path first
        try:
            response = await super().get_response(path, scope)
            if response.status_code != 404:
                # Serve the entry page with the runtime config written in
                if path.endswith(".html"):
                    if rel_path in self._processed_cache:
                        return self._with_csp(
                            Response(
                                content=self._processed_cache[rel_path],
                                media_type="text/html",
                                headers={"Cache-Control": REVALIDATE_CACHE_CONTROL},
                            ),
                            rel_path,
                        )
                    # No runtime config configured — still needs CSP
                    return self._with_csp(response, rel_path)
                # Handle index.html when path is "." or "" (root directory request)
                # StaticFiles serves index.html for directory requests with path="."
                if rel_path in ("", ".", "/"):
                    if "index.html" in self._processed_cache:
                        return self._with_csp(
                            Response(
                                content=self._processed_cache["index.html"],
                                media_type="text/html",
                                headers={"Cache-Control": REVALIDATE_CACHE_CONTROL},
                            ),
                            "index.html",
                        )
                    # No runtime config configured — still needs CSP
                    return self._with_csp(response, "index.html")
                return response
        except Exception:
            pass

        # Client routes may end in a file extension (e.g. a file-preview URL);
        # fall back to index.html for navigations even then. Asset fetches 404.
        if not self._has_file_extension(path) or self._accepts_html(scope):
            # Try adding .html extension
            html_path = rel_path.rstrip("/") + ".html"
            full_path = Path(str(self.directory)) / html_path

            if full_path.is_file():
                return self._serve_file(html_path, full_path, "text/html")

            # Fall back to index.html for SPA routing
            index_path = Path(str(self.directory)) / "index.html"
            if index_path.is_file():
                return self._serve_file("index.html", index_path, "text/html")

        # Return the original response (likely 404)
        return await super().get_response(path, scope)

    def _serve_file(self, rel_path: str, file_path: Path, media_type: str) -> Response:
        """Serve a file, using cached pre-processed content if available.

        Args:
            rel_path: Relative path for cache lookup
            file_path: Full path to the file
            media_type: MIME type for the response

        Returns:
            Response with file content (pre-processed if it was cached)
        """
        # Use pre-processed cache if available
        if rel_path in self._processed_cache:
            response = Response(content=self._processed_cache[rel_path], media_type=media_type)
        else:
            # Otherwise read from disk (no runtime config configured)
            content = file_path.read_text(encoding="utf-8")
            response = Response(content=content, media_type=media_type)
        response.headers["Cache-Control"] = cache_control_for(rel_path)

        if media_type == "text/html":
            return self._with_csp(response, rel_path)
        return response

    @staticmethod
    def _has_file_extension(path: str) -> bool:
        """Check if the path appears to have a file extension."""
        # Get the last component of the path
        basename = os.path.basename(path.rstrip("/"))
        # Check if it has a dot followed by characters (file extension)
        if "." in basename:
            parts = basename.rsplit(".", 1)
            # Make sure there's actually an extension (not just a hidden file)
            return len(parts) == 2 and len(parts[1]) > 0
        return False
