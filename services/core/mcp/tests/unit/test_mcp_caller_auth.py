# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Unit tests for per-caller MCP authentication.

A fake platform stands in for NeMo Helix: it authenticates bearer tokens and decides workspace
access from the token it receives, the way the real platform does. No running instance is needed.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from unittest.mock import MagicMock

import httpx
import pytest
from fastmcp import FastMCP
from fastmcp.server.auth import AccessToken
from nemo_helix_plugin.client.client import AsyncNemoClient
from nhx.core.mcp import main as mcp_main
from nhx.core.mcp.auth import (
    AUTH_TOKEN_ENV_VAR,
    MCPAuthConfigError,
    PlatformTokenVerifier,
    require_authorization_endpoint,
)
from nhx.core.mcp.server import create_server

PLATFORM_URL = "https://platform.test"
ALICE_KEY = "alice-access-key"
BOB_KEY = "bob-access-key"
TOKEN_USERS = {
    ALICE_KEY: ("alice", "access_key"),
    BOB_KEY: ("bob", "access_key"),
    "svc-token": ("svc", "workload_access_token"),
}
WORKSPACE_OWNERS = {"alice-ws": "alice", "bob-ws": "bob"}
SERVER_IDENTITY_HEADERS = {"X-NHX-Principal-Id": "service:nemo-mcp", "X-NHX-Actor-Aliases": "service:nemo-mcp"}

INITIALIZE_BODY = {
    "jsonrpc": "2.0",
    "id": 1,
    "method": "initialize",
    "params": {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "t", "version": "0"}},
}
MCP_HEADERS = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream"}


class FakePlatform:
    """Records every request and answers from the bearer token alone."""

    def __init__(self, *, outage: bool = False) -> None:
        self.requests: list[httpx.Request] = []
        self.outage = outage

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if self.outage:
            return httpx.Response(503, json={"detail": "unavailable"})
        bearer = request.headers.get("authorization", "").removeprefix("Bearer ")
        principal = TOKEN_USERS.get(bearer)
        if principal is None:
            return httpx.Response(401, json={"detail": "Invalid bearer token"})
        user, token_kind = principal
        path = request.url.path
        if path == "/apis/auth/authenticate":
            return httpx.Response(200, json={"principal": user, "token_kind": token_kind, "jti": f"jti-{user}"})
        if path == "/apis/entities/v2/workspaces":
            names = [name for name, owner in WORKSPACE_OWNERS.items() if owner == user]
            now = datetime.now(UTC).isoformat()
            data = [{"id": f"id-{n}", "name": n, "created_at": now, "updated_at": now} for n in names]
            pagination = {"page": 1, "page_size": 50, "current_page_size": len(data), "total_pages": 1}
            return httpx.Response(200, json={"data": data, "pagination": {**pagination, "total_results": len(data)}})
        if request.method == "DELETE" and path.startswith("/apis/entities/v2/workspaces/"):
            name = path.rsplit("/", 1)[1]
            if WORKSPACE_OWNERS.get(name) != user:
                return httpx.Response(403, json={"detail": f"{user} cannot delete workspace {name}"})
            return httpx.Response(200, json={"message": "deleted", "id": f"id-{name}"})
        return httpx.Response(404, json={"detail": "not found"})

    def calls_to(self, path: str) -> list[httpx.Request]:
        return [r for r in self.requests if r.url.path == path]


def _platform_client(platform: FakePlatform, **headers: str) -> AsyncNemoClient:
    """A server-identity client whose trusted headers must never reach the platform as a caller."""
    http_client = httpx.AsyncClient(transport=httpx.MockTransport(platform))
    return AsyncNemoClient(base_url=PLATFORM_URL, http_client=http_client, default_headers=headers or None)


@pytest.fixture
def platform() -> FakePlatform:
    return FakePlatform()


class TestPlatformTokenVerifier:
    @pytest.mark.asyncio
    async def test_valid_access_key_identifies_the_caller(self, platform: FakePlatform) -> None:
        access = await PlatformTokenVerifier(_platform_client(platform)).verify_token(ALICE_KEY)
        assert access is not None
        assert (access.subject, access.client_id, access.token) == ("alice", "alice", ALICE_KEY)

    @pytest.mark.asyncio
    async def test_unknown_token_is_rejected(self, platform: FakePlatform) -> None:
        assert await PlatformTokenVerifier(_platform_client(platform)).verify_token("nope") is None

    @pytest.mark.asyncio
    async def test_workload_token_is_rejected_even_though_the_platform_accepts_it(self, platform: FakePlatform) -> None:
        assert await PlatformTokenVerifier(_platform_client(platform)).verify_token("svc-token") is None

    @pytest.mark.asyncio
    async def test_check_sends_only_the_callers_token(self, platform: FakePlatform) -> None:
        verifier = PlatformTokenVerifier(_platform_client(platform, **SERVER_IDENTITY_HEADERS))
        await verifier.verify_token(ALICE_KEY)
        (request,) = platform.calls_to("/apis/auth/authenticate")
        assert request.headers["authorization"] == f"Bearer {ALICE_KEY}"
        assert not [h for h in request.headers if h.lower().startswith(("x-nhx-principal", "x-nhx-actor"))]

    @pytest.mark.asyncio
    async def test_verified_token_is_cached_but_rejections_are_not(self, platform: FakePlatform) -> None:
        verifier = PlatformTokenVerifier(_platform_client(platform))
        await verifier.verify_token(ALICE_KEY)
        await verifier.verify_token(ALICE_KEY)
        await verifier.verify_token("nope")
        await verifier.verify_token("nope")
        assert len(platform.calls_to("/apis/auth/authenticate")) == 3

    @pytest.mark.asyncio
    async def test_platform_outage_raises_instead_of_rejecting(self) -> None:
        verifier = PlatformTokenVerifier(_platform_client(FakePlatform(outage=True)))
        with pytest.raises(Exception, match="503"):
            await verifier.verify_token(ALICE_KEY)

    def test_cleartext_remote_platform_is_refused_at_startup(self) -> None:
        client = AsyncNemoClient(base_url="http://platform.example.com")
        with pytest.raises(MCPAuthConfigError, match="cleartext"):
            require_authorization_endpoint(client)

    @pytest.mark.parametrize("url", ["https://platform.example.com", "http://127.0.0.1:8080"])
    def test_https_and_loopback_platforms_are_accepted(self, url: str) -> None:
        require_authorization_endpoint(AsyncNemoClient(base_url=url))


class TestToolsActAsTheCaller:
    @staticmethod
    def _server(platform: FakePlatform, **kwargs: object) -> tuple[FastMCP, AsyncNemoClient]:
        client = _platform_client(platform, **SERVER_IDENTITY_HEADERS)
        server = create_server(
            PLATFORM_URL, auth=PlatformTokenVerifier(client), caller_platform_client=client, **kwargs
        )
        return server, client

    @staticmethod
    def _as(monkeypatch: pytest.MonkeyPatch, token: str | None) -> None:
        access = AccessToken(token=token, client_id="c", scopes=[], subject="s") if token else None
        monkeypatch.setattr("nhx.core.mcp.caller.get_access_token", lambda: access)

    @pytest.mark.asyncio
    async def test_platform_sees_the_callers_token_and_no_server_identity(
        self, platform: FakePlatform, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        server, _ = self._server(platform)
        self._as(monkeypatch, ALICE_KEY)
        result = await server.call_tool("list_workspaces", {})
        listed = json.loads(result.content[0].text)
        assert [w["name"] for w in listed["workspaces"]] == ["alice-ws"]
        (request,) = platform.calls_to("/apis/entities/v2/workspaces")
        assert request.headers["authorization"] == f"Bearer {ALICE_KEY}"
        assert not [h for h in request.headers if h.lower().startswith(("x-nhx-principal", "x-nhx-actor"))]

    @pytest.mark.asyncio
    async def test_other_users_workspace_is_forbidden(
        self, platform: FakePlatform, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        server, _ = self._server(platform, enable_destructive_tools=True)
        self._as(monkeypatch, ALICE_KEY)
        result = await server.call_tool("delete_workspace", {"name": "bob-ws"})
        error = json.loads(result.content[0].text)["error"]
        assert error["code"] == "PermissionDeniedError"
        assert error["message"] == "alice cannot delete workspace bob-ws"

    @pytest.mark.asyncio
    async def test_own_workspace_can_be_deleted(self, platform: FakePlatform, monkeypatch: pytest.MonkeyPatch) -> None:
        server, _ = self._server(platform, enable_destructive_tools=True)
        self._as(monkeypatch, ALICE_KEY)
        result = await server.call_tool("delete_workspace", {"name": "alice-ws"})
        assert json.loads(result.content[0].text)["success"] is True

    @pytest.mark.asyncio
    async def test_missing_caller_never_falls_back_to_the_server(
        self, platform: FakePlatform, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        server, _ = self._server(platform)
        self._as(monkeypatch, None)
        result = await server.call_tool("list_workspaces", {})
        assert json.loads(result.content[0].text)["success"] is False
        assert platform.requests == []

    def test_verifier_without_caller_client_is_refused(self, platform: FakePlatform) -> None:
        client = _platform_client(platform)
        with pytest.raises(ValueError, match="requires caller_platform_client"):
            create_server(PLATFORM_URL, auth=PlatformTokenVerifier(client))

    def test_caller_client_without_auth_provider_is_refused(self, platform: FakePlatform) -> None:
        with pytest.raises(ValueError, match="requires an auth provider"):
            create_server(PLATFORM_URL, caller_platform_client=_platform_client(platform))


class TestHttpTransport:
    @staticmethod
    async def _post(
        platform: FakePlatform,
        headers: dict[str, str],
    ) -> httpx.Response:
        client = _platform_client(platform)
        server = create_server(PLATFORM_URL, auth=PlatformTokenVerifier(client), caller_platform_client=client)
        app = server.http_app(transport="streamable-http", host_origin_protection="auto")
        async with app.router.lifespan_context(app):
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app, raise_app_exceptions=False), base_url="http://test"
            ) as http:
                return await http.post("/mcp", json=INITIALIZE_BODY, headers={**MCP_HEADERS, **headers})

    @pytest.mark.asyncio
    async def test_request_without_credential_is_401(self, platform: FakePlatform) -> None:
        assert (await self._post(platform, {})).status_code == 401

    @pytest.mark.asyncio
    async def test_request_with_unknown_credential_is_401(self, platform: FakePlatform) -> None:
        assert (await self._post(platform, {"Authorization": "Bearer nope"})).status_code == 401

    @pytest.mark.asyncio
    async def test_request_with_workload_credential_is_401(self, platform: FakePlatform) -> None:
        assert (await self._post(platform, {"Authorization": "Bearer svc-token"})).status_code == 401

    @pytest.mark.asyncio
    async def test_request_with_valid_access_key_is_accepted(self, platform: FakePlatform) -> None:
        assert (await self._post(platform, {"Authorization": f"Bearer {ALICE_KEY}"})).status_code == 200

    @pytest.mark.asyncio
    async def test_platform_outage_is_a_server_error_not_a_401(self) -> None:
        response = await self._post(FakePlatform(outage=True), {"Authorization": f"Bearer {ALICE_KEY}"})
        assert response.status_code == 500

    @pytest.mark.asyncio
    async def test_session_cannot_be_used_by_another_caller(self, platform: FakePlatform) -> None:
        client = _platform_client(platform)
        server = create_server(PLATFORM_URL, auth=PlatformTokenVerifier(client), caller_platform_client=client)
        app = server.http_app(transport="streamable-http", host_origin_protection="auto")
        async with app.router.lifespan_context(app):
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as http:
                init = await http.post(
                    "/mcp", json=INITIALIZE_BODY, headers={**MCP_HEADERS, "Authorization": f"Bearer {ALICE_KEY}"}
                )
                session_id = init.headers["mcp-session-id"]
                listing = {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}}
                reuse = await http.post(
                    "/mcp",
                    json=listing,
                    headers={**MCP_HEADERS, "Authorization": f"Bearer {BOB_KEY}", "mcp-session-id": session_id},
                )
        assert reuse.status_code == 404


class TestToolCallsOverHttp:
    """Real FastMCP auth and session handling end to end; only the platform is fake."""

    @staticmethod
    async def _call_tool(
        http: httpx.AsyncClient, key: str, name: str, arguments: dict[str, object]
    ) -> dict[str, object]:
        auth = {**MCP_HEADERS, "Authorization": f"Bearer {key}"}
        init = await http.post("/mcp", json=INITIALIZE_BODY, headers=auth)
        session = {**auth, "mcp-session-id": init.headers["mcp-session-id"]}
        await http.post("/mcp", json={"jsonrpc": "2.0", "method": "notifications/initialized"}, headers=session)
        call = {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": name, "arguments": arguments}}
        response = await http.post("/mcp", json=call, headers=session)
        data_lines = [line[5:] for line in response.text.splitlines() if line.startswith("data:")]
        message = json.loads(data_lines[-1] if data_lines else response.text)
        return json.loads(message["result"]["content"][0]["text"])

    @staticmethod
    def _app(platform: FakePlatform, **server_headers: str) -> tuple[object, AsyncNemoClient]:
        client = _platform_client(platform, **server_headers)
        server = create_server(
            PLATFORM_URL,
            auth=PlatformTokenVerifier(client),
            caller_platform_client=client,
            enable_destructive_tools=True,
        )
        return server.http_app(transport="streamable-http", host_origin_protection="auto"), client

    @pytest.mark.asyncio
    async def test_each_caller_lists_only_their_own_workspaces(self, platform: FakePlatform) -> None:
        app, _ = self._app(platform, **SERVER_IDENTITY_HEADERS)
        async with app.router.lifespan_context(app):  # type: ignore[attr-defined]
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as http:
                alice = await self._call_tool(http, ALICE_KEY, "list_workspaces", {})
                bob = await self._call_tool(http, BOB_KEY, "list_workspaces", {})

        assert [w["name"] for w in alice["workspaces"]] == ["alice-ws"]  # type: ignore[attr-defined]
        assert [w["name"] for w in bob["workspaces"]] == ["bob-ws"]  # type: ignore[attr-defined]
        listings = platform.calls_to("/apis/entities/v2/workspaces")
        assert [r.headers["authorization"] for r in listings] == [f"Bearer {ALICE_KEY}", f"Bearer {BOB_KEY}"]
        assert not [h for r in platform.requests for h in r.headers if h.lower().startswith("x-nhx-principal")]

    @pytest.mark.asyncio
    async def test_other_users_workspace_is_forbidden_by_the_platform(self, platform: FakePlatform) -> None:
        app, _ = self._app(platform)
        async with app.router.lifespan_context(app):  # type: ignore[attr-defined]
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as http:
                result = await self._call_tool(http, BOB_KEY, "delete_workspace", {"name": "alice-ws"})

        assert result["error"]["code"] == "PermissionDeniedError"  # type: ignore[index]
        delete = next(r for r in platform.requests if r.method == "DELETE")
        assert delete.headers["authorization"] == f"Bearer {BOB_KEY}"


class TestCliStartup:
    @pytest.fixture
    def create_server_stub(self, monkeypatch: pytest.MonkeyPatch) -> MagicMock:
        stub = MagicMock()
        monkeypatch.setattr(mcp_main, "create_server", stub)
        monkeypatch.delenv(AUTH_TOKEN_ENV_VAR, raising=False)
        monkeypatch.setattr(mcp_main, "get_async_nemo_client", lambda **_: AsyncNemoClient(base_url=PLATFORM_URL))
        return stub

    @staticmethod
    def _run_main(monkeypatch: pytest.MonkeyPatch, *argv: str) -> None:
        monkeypatch.setattr("sys.argv", ["nemo-mcp", *argv])
        mcp_main.main()

    def test_per_caller_auth_passes_verifier_and_platform_client(
        self, monkeypatch: pytest.MonkeyPatch, create_server_stub: MagicMock
    ) -> None:
        self._run_main(monkeypatch, "--transport", "streamable-http", "--per-caller-auth")
        kwargs = create_server_stub.call_args.kwargs
        assert isinstance(kwargs["auth"], PlatformTokenVerifier)
        assert isinstance(kwargs["caller_platform_client"], AsyncNemoClient)

    @pytest.mark.parametrize(
        ("argv", "message"),
        [
            (["--per-caller-auth"], "only applies to --transport streamable-http"),
            (["--transport", "streamable-http", "--per-caller-auth", "--allow-unauthenticated"], "cannot be combined"),
        ],
    )
    def test_unsafe_per_caller_combinations_exit_before_serving(
        self,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
        create_server_stub: MagicMock,
        argv: list[str],
        message: str,
    ) -> None:
        with pytest.raises(SystemExit) as exc_info:
            self._run_main(monkeypatch, *argv)
        assert exc_info.value.code == 2
        assert message in capsys.readouterr().err
        create_server_stub.assert_not_called()

    def test_per_caller_auth_with_shared_token_is_rejected(
        self, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], create_server_stub: MagicMock
    ) -> None:
        monkeypatch.setenv(AUTH_TOKEN_ENV_VAR, "s3cret-token-0123456789")
        with pytest.raises(SystemExit):
            self._run_main(monkeypatch, "--transport", "streamable-http", "--per-caller-auth")
        assert f"cannot be combined with {AUTH_TOKEN_ENV_VAR}" in capsys.readouterr().err
        create_server_stub.assert_not_called()

    def test_per_caller_auth_on_cleartext_remote_platform_is_refused(
        self, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], create_server_stub: MagicMock
    ) -> None:
        monkeypatch.setattr(
            mcp_main, "get_async_nemo_client", lambda **_: AsyncNemoClient(base_url="http://platform.example.com")
        )
        with pytest.raises(SystemExit):
            self._run_main(monkeypatch, "--transport", "streamable-http", "--per-caller-auth")
        assert "cleartext" in capsys.readouterr().err
        create_server_stub.assert_not_called()

    def test_shared_token_still_works_but_warns_it_is_deprecated(
        self, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, create_server_stub: MagicMock
    ) -> None:
        monkeypatch.setenv(AUTH_TOKEN_ENV_VAR, "s3cret-token-0123456789")
        self._run_main(monkeypatch, "--transport", "streamable-http")
        assert "deprecated" in caplog.text
        assert create_server_stub.call_args.kwargs["caller_platform_client"] is None
