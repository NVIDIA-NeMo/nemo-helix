# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Unit tests for the SPAStaticFiles handler."""

import json
import re
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from nhx.studio.static_files import (
    DEFAULT_CSP,
    RUNTIME_CONFIG_ELEMENT_ID,
    SPAStaticFiles,
    build_csp,
    inject_runtime_config,
    render_runtime_config,
)


@pytest.fixture()
def static_dir(tmp_path: Path) -> Path:
    """Minimal static directory with index.html and an asset."""
    index = tmp_path / "index.html"
    index.write_text("<html><body>hello</body></html>", encoding="utf-8")
    assets = tmp_path / "assets"
    assets.mkdir()
    (assets / "main.js").write_text("console.log('hi')", encoding="utf-8")
    return tmp_path


@pytest.fixture()
def client(static_dir: Path) -> TestClient:
    app = FastAPI()
    app.mount(
        "/studio",
        SPAStaticFiles(directory=str(static_dir), html=True, csp_header=DEFAULT_CSP),
        name="studio-static",
    )
    return TestClient(app, raise_server_exceptions=True)


class TestCSPHeader:
    """CSP must be present on every HTML response, with or without preprocessing."""

    def test_root_path_has_csp(self, client: TestClient):
        response = client.get("/studio/")
        assert response.status_code == 200
        assert "Content-Security-Policy" in response.headers

    def test_index_html_direct_has_csp(self, client: TestClient):
        response = client.get("/studio/index.html")
        assert response.status_code == 200
        assert "Content-Security-Policy" in response.headers

    def test_csp_value_matches_default(self, client: TestClient):
        response = client.get("/studio/")
        assert response.headers["Content-Security-Policy"] == DEFAULT_CSP

    def test_js_asset_has_no_csp(self, client: TestClient):
        response = client.get("/studio/assets/main.js")
        assert response.status_code == 200
        assert "Content-Security-Policy" not in response.headers

    def test_inline_importmap_hash_added_to_script_src(self, tmp_path: Path):
        """Inline <script type="importmap"> content must be authorized via sha256 in CSP."""
        import base64
        import hashlib

        importmap_content = '{"imports":{"react":"/vendor/react.js"}}'
        index = tmp_path / "index.html"
        index.write_text(
            f'<html><head><script type="importmap">{importmap_content}</script></head></html>',
            encoding="utf-8",
        )
        app = FastAPI()
        app.mount(
            "/studio",
            SPAStaticFiles(directory=str(tmp_path), html=True, csp_header=DEFAULT_CSP),
            name="studio-static",
        )
        c = TestClient(app)
        response = c.get("/studio/")
        csp = response.headers["Content-Security-Policy"]
        expected_hash = base64.b64encode(hashlib.sha256(importmap_content.encode()).digest()).decode()
        assert f"'sha256-{expected_hash}'" in csp
        assert "script-src 'self' 'sha256-" in csp

    def test_no_csp_when_disabled(self, static_dir: Path):
        app = FastAPI()
        app.mount(
            "/studio",
            SPAStaticFiles(directory=str(static_dir), html=True, csp_header=None),
            name="studio-static",
        )
        c = TestClient(app)
        response = c.get("/studio/")
        assert response.status_code == 200
        assert "Content-Security-Policy" not in response.headers


def _directive(csp: str, name: str) -> str:
    """Return the value of the named CSP directive, e.g. _directive(csp, 'script-src')."""
    for part in csp.split(";"):
        part = part.strip()
        if part.startswith(f"{name} "):
            return part[len(name) + 1 :]
    raise AssertionError(f"directive {name!r} not found in {csp!r}")


class TestBuildCSP:
    """build_csp folds configured cross-origin endpoints into the right directives."""

    def test_no_args_is_fully_same_origin(self):
        csp = build_csp()
        assert csp == DEFAULT_CSP
        assert _directive(csp, "connect-src") == "'self'"
        assert _directive(csp, "script-src") == "'self'"
        assert _directive(csp, "frame-src") == "'none'"

    def test_media_allows_authenticated_blob_playback(self):
        csp = build_csp()
        assert _directive(csp, "media-src") == "'self' blob:"
        assert _directive(csp, "object-src") == "'none'"
        assert _directive(csp, "frame-ancestors") == "'none'"

    def test_connect_src_url_contributes_origin(self):
        csp = build_csp(connect_src_urls=("https://api.example.com",))
        assert _directive(csp, "connect-src") == "'self' https://api.example.com"
        assert _directive(csp, "script-src") == "'self'"

    def test_script_src_url_contributes_origin(self):
        csp = build_csp(script_src_urls=("https://cdn.example.com",))
        assert _directive(csp, "script-src") == "'self' https://cdn.example.com"

    def test_frame_src_switches_from_none_to_self_plus_origin(self):
        csp = build_csp(frame_src_urls=("https://issuer.example.com",))
        assert _directive(csp, "frame-src") == "'self' https://issuer.example.com"

    def test_only_scheme_host_port_kept_not_path_or_query(self):
        """A path/query in a configured URL must not leak into the directive."""
        csp = build_csp(connect_src_urls=("https://api.example.com:8443/apis/v2?x=1",))
        assert _directive(csp, "connect-src") == "'self' https://api.example.com:8443"

    def test_empty_and_relative_urls_contribute_nothing(self):
        csp = build_csp(
            connect_src_urls=("", "/apis/plugins", "not-a-url", "ftp://x/y"),
            script_src_urls=("",),
            frame_src_urls=("",),
        )
        assert _directive(csp, "connect-src") == "'self'"
        assert _directive(csp, "script-src") == "'self'"
        assert _directive(csp, "frame-src") == "'none'"

    def test_origins_deduped_preserving_order(self):
        csp = build_csp(
            connect_src_urls=(
                "https://a.example.com/one",
                "https://b.example.com",
                "https://a.example.com/two",
            )
        )
        assert _directive(csp, "connect-src") == "'self' https://a.example.com https://b.example.com"


class TestSPAFallback:
    """Client-side routes must fall back to index.html, including extension-bearing ones."""

    def test_extensionless_route_falls_back_to_index(self, client: TestClient):
        response = client.get("/studio/workspaces/default/filesets/kern")
        assert response.status_code == 200
        assert response.text == "<html><body>hello</body></html>"

    def test_extension_route_falls_back_for_navigation(self, client: TestClient):
        """A file preview URL ending in .md is a client route, not a static asset."""
        response = client.get(
            "/studio/workspaces/default/filesets/kern/file/failure-classes/2026-10-04/report.md",
            headers={"Accept": "text/html"},
        )
        assert response.status_code == 200
        assert response.text == "<html><body>hello</body></html>"

    def test_missing_asset_still_404s_for_asset_fetch(self, client: TestClient):
        """Script/link fetches (Accept: */*) must not receive index.html for missing files."""
        response = client.get("/studio/assets/missing.js")
        assert response.status_code == 404


class TestHasFileExtension:
    """Tests for the _has_file_extension method."""

    def test_nested_path_with_extension(self):
        assert SPAStaticFiles._has_file_extension("assets/main.12345.js") is True

    def test_nested_path_without_extension(self):
        assert SPAStaticFiles._has_file_extension("workspaces/123/models") is False

    def test_path_with_trailing_slash(self):
        assert SPAStaticFiles._has_file_extension("dashboard/") is False

    def test_hidden_file_has_extension(self):
        # .gitignore should be considered as having an extension
        assert SPAStaticFiles._has_file_extension(".gitignore") is True

    def test_empty_path(self):
        assert SPAStaticFiles._has_file_extension("") is False

    def test_root_path(self):
        assert SPAStaticFiles._has_file_extension("/") is False


def _runtime_config_from(html: str) -> dict[str, str]:
    """Parse the runtime config element back out of a served page, as the browser would."""
    match = re.search(
        rf'<script type="application/json" id="{RUNTIME_CONFIG_ELEMENT_ID}">(.*?)</script>', html, re.DOTALL
    )
    assert match is not None, f"no runtime config element in {html!r}"
    return json.loads(match.group(1))


class TestRuntimeConfig:
    """The runtime config reaches the UI as a JSON block in its HTML; JS is served as built."""

    SETTINGS = {"VITE_PLATFORM_BASE_URL": "https://api.example.com", "VITE_FF_EVALS_ENABLED": "true"}

    @pytest.fixture()
    def config_dir(self, tmp_path: Path) -> Path:
        (tmp_path / "index.html").write_text(
            '<html><head><script type="module" src="/studio/assets/main.js"></script></head><body></body></html>',
            encoding="utf-8",
        )
        assets = tmp_path / "assets"
        assets.mkdir()
        (assets / "main.js").write_text("const env = {VITE_PLATFORM_BASE_URL: ''};", encoding="utf-8")
        # Other HTML in the build output that does not run the app.
        (tmp_path / "stats.html").write_text("<html><head></head><body>report</body></html>", encoding="utf-8")
        reports = tmp_path / "reports"
        reports.mkdir()
        (reports / "index.html").write_text("<html><head></head><body>nested</body></html>", encoding="utf-8")
        return tmp_path

    @pytest.fixture()
    def config_client(self, config_dir: Path) -> TestClient:
        app = FastAPI()
        app.mount(
            "/studio",
            SPAStaticFiles(directory=str(config_dir), html=True, runtime_config=self.SETTINGS),
            name="studio-static",
        )
        return TestClient(app)

    @pytest.mark.parametrize("path", ["/studio/", "/studio/index.html", "/studio/workspaces/default/jobs"])
    def test_every_page_carries_the_config(self, config_client: TestClient, path: str):
        response = config_client.get(path)
        assert response.status_code == 200
        assert _runtime_config_from(response.text) == self.SETTINGS

    def test_config_precedes_every_script(self, config_client: TestClient):
        html = config_client.get("/studio/").text
        assert html.index("<script") == html.index('<script type="application/json"')

    def test_javascript_is_served_unmodified(self, config_client: TestClient, config_dir: Path):
        response = config_client.get("/studio/assets/main.js")
        assert response.status_code == 200
        assert response.text == (config_dir / "assets" / "main.js").read_text(encoding="utf-8")

    @pytest.mark.parametrize(
        ("path", "file"), [("/studio/stats.html", "stats.html"), ("/studio/reports/", "reports/index.html")]
    )
    def test_other_html_is_served_as_built(self, config_client: TestClient, config_dir: Path, path: str, file: str):
        """Only the app's entry page gets the config; reports like stats.html are not held in memory or altered."""
        response = config_client.get(path)
        assert response.status_code == 200
        assert response.text == (config_dir / file).read_text(encoding="utf-8")

    def test_without_runtime_config_html_is_served_as_built(self, client: TestClient):
        assert client.get("/studio/").text == "<html><body>hello</body></html>"

    def test_json_data_block_needs_no_csp_allowance(self, config_dir: Path):
        app = FastAPI()
        app.mount(
            "/studio",
            SPAStaticFiles(directory=str(config_dir), html=True, runtime_config=self.SETTINGS),
            name="studio-static",
        )
        response = TestClient(app).get("/studio/")
        assert response.headers["content-security-policy"] == DEFAULT_CSP


class TestRenderRuntimeConfig:
    def test_values_cannot_close_the_element(self):
        hostile = {"VITE_DEFAULT_MODEL": "</script><script>alert(1)</script><!--"}
        element = render_runtime_config(hostile)
        inner = element.removeprefix(f'<script type="application/json" id="{RUNTIME_CONFIG_ELEMENT_ID}">')
        inner = inner.removesuffix("</script>")
        assert "<" not in inner and ">" not in inner
        assert json.loads(inner) == hostile

    def test_ampersands_round_trip(self):
        settings = {"VITE_AUTH_SCOPES": "a&b"}
        assert _runtime_config_from(render_runtime_config(settings)) == settings

    def test_injects_at_the_top_of_head_case_insensitively(self):
        page = '<HTML><HEAD><script type="module" src="a.js"></script></HEAD><body></body></HTML>'
        html = inject_runtime_config(page, {"A": "1"})
        assert html == page.replace("<HEAD>", "<HEAD>" + render_runtime_config({"A": "1"}))

    def test_keeps_a_leading_meta_charset_first(self):
        page = (
            '<!doctype html><html><head>\n  <meta charset="UTF-8" />\n  <script type="module"></script></head></html>'
        )
        html = inject_runtime_config(page, {"A": "1"})
        charset_end = html.index('<meta charset="UTF-8" />') + len('<meta charset="UTF-8" />')
        assert html.index("<script") == charset_end

    @pytest.mark.parametrize(
        ("page", "after"),
        [
            ("<!doctype html><html lang='en'><head><title>x</title><body></body></html>", "<head>"),
            ("<!doctype html><html lang='en'><body></body></html>", "<html lang='en'>"),
            ("<!DOCTYPE html><p>bare</p>", "<!DOCTYPE html>"),
        ],
    )
    def test_without_head_close_keeps_the_doctype_first(self, page: str, after: str):
        html = inject_runtime_config(page, {"A": "1"})
        assert html.startswith(page[:15])
        assert html.index(after) + len(after) == html.index("<script")
        assert html.replace(render_runtime_config({"A": "1"}), "") == page

    def test_prepends_when_there_is_nothing_to_follow(self):
        html = inject_runtime_config("<p>bare</p>", {"A": "1"})
        assert html.startswith('<script type="application/json"')
        assert html.endswith("<p>bare</p>")
