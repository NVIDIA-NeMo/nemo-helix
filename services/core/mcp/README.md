<!-- SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved. -->
<!-- SPDX-License-Identifier: Apache-2.0 -->

# NeMo MCP Server

Model Context Protocol (MCP) server for NeMo Helix.

## Overview

This MCP server exposes NeMo Helix functionality to AI assistants through the Model Context Protocol. It provides curated, workflow-oriented tools designed for agent-friendly interactions.

Located in `services/core/mcp/`, this is a core infrastructure service that follows the NeMo Helix v2 architecture patterns.

## Installation

```bash
# Install as part of workspace
uv sync --all-packages

# Or install just this service
uv pip install -e services/core/mcp
```

## Usage

### Start the Server

```bash
# Start with stdio transport
uv run nemo-mcp

# Or with custom configuration
uv run nemo-mcp --base-url https://your-nhx-instance.com

# With HTTP transport: each caller sends their own platform access key
uv run nemo-mcp --transport streamable-http --port 8000 --per-caller-auth

# Local debugging without authentication (loopback hosts only)
uv run nemo-mcp --transport streamable-http --port 8000 --allow-unauthenticated
```

### Security

The HTTP transport refuses to start without an authentication mode, and `--per-caller-auth` is the one to use:

- **Per-caller authentication (`--per-caller-auth`):** each caller sends their own platform credential as
  `Authorization: Bearer <credential>`, an access key or an OIDC access token. The server asks the platform to
  authenticate it (`/apis/auth/authenticate`). A missing or invalid credential gets `401`. A platform outage gets a
  `5xx`, not a `401`. A successful check is cached for 30 seconds, so a revoked credential can still reach the server
  for up to 30 seconds; the platform rejects it on every tool call, which then returns an error result. Rejected
  credentials are not cached, so each one costs the platform a check: for a non-loopback `--host`, rate-limit in front
  of the server.
- **Tools act as the caller:** each tool call sends the caller's credential to the platform, so the caller's own
  workspace permissions apply. A workspace the caller cannot access returns a `PermissionDeniedError` result, and
  workspaces the caller creates are attributed to them.
  A tool call without an authenticated caller fails; it never falls back to the server's identity.
- **Credentials accepted:** access keys, OIDC access tokens and the platform's own user tokens. Workload tokens are
  refused. Clients paste an access
  key; the server does not run an OAuth flow, so short-lived OIDC tokens must be refreshed by the client.
- **Not the MCP authorization spec:** the caller's credential is forwarded to the platform without an audience check
  for the MCP server. Create access keys for MCP clients with only the access they need.
- **Platform address:** per-caller mode sends credentials to the platform, so the platform URL must be `https://`,
  a unix socket or loopback HTTP. The server refuses to start with a cleartext remote platform URL. A cleartext remote
  per-service URL override (`NHX_<SERVICE>_URL`) is refused on the first request instead.
- **Transport encryption:** the server itself serves plain HTTP, so the credential is sent unencrypted to it. For any
  non-loopback `--host`, terminate TLS in front of the server (reverse proxy) or use an encrypted tunnel (SSH, VPN).
- **Host and Origin checks:** the HTTP transport rejects requests whose `Host` or `Origin` header is not trusted
  (FastMCP `host_origin_protection="auto"`), which blocks DNS rebinding against a loopback-bound server. When a TLS
  proxy forwards to the server over loopback and keeps the public `Host`, requests are rejected with 421 unless that
  hostname is allowed: set `FASTMCP_HTTP_ALLOWED_HOSTS='["mcp.example.com"]'` on the server.
  With a non-loopback `--host`, `"auto"` checks `Host` and `Origin` only when `FASTMCP_HTTP_ALLOWED_HOSTS` is set:
  set it to the hostnames clients use, and requests for any other host are rejected with 421. For a non-loopback
  `--host`, also restrict who can reach the port (firewall or private network).
- **Sessions:** an MCP session belongs to the caller who opened it. Another caller using its session ID gets `404`.
- **Shared token (deprecated):** `NHX_MCP_AUTH_TOKEN` (at least 16 printable ASCII characters, no leading or trailing
  whitespace) still works, sent as `Authorization: Bearer <token>`, and logs a warning at startup. It only controls who
  can reach the server: every tool call uses the server's own platform identity, so everyone with the token has the
  server's full access, and the platform records the server, not the person. Use it only for a platform with
  authentication off, where `--per-caller-auth` has nothing to check. It cannot be combined with `--per-caller-auth`.
- **No anonymous non-loopback binds:** `--allow-unauthenticated` is accepted only when `--host` is a loopback address.
- **Unauthenticated loopback is still reachable by local processes.** Use `--allow-unauthenticated` only for short
  debugging sessions, and it cannot be combined with `--enable-destructive-tools`.
- **Destructive tools are off by default:** `delete_workspace` is registered only with `--enable-destructive-tools`,
  on every transport. Deleting a workspace cascades to everything in it, and an LLM client can be steered into calling
  it by injected content.
- **stdio:** the transport has no inbound authentication. It is a local pipe, and platform calls use the server
  process's own credentials.
- **Audit:** the platform has no built-in audit log. In per-caller mode it records the caller on what they create
  (`created_by`), and the server logs the caller for each tool call (`MCP tool <name> called by <principal>`).

### Upgrade notes

- `--per-caller-auth` is new. With it, each caller authenticates with their own platform credential, and the tools
  act as that caller. The platform must have authentication enabled with access keys or OIDC; with it off, callers
  are refused. Workspaces created through the shared token were created by the server's own identity, so callers
  may need access granted before they can use them.
- `NHX_MCP_AUTH_TOKEN` is deprecated and will be removed in a later release. On a platform with authentication
  enabled, move HTTP clients to `--per-caller-auth` and per-user access keys. A platform with authentication off will
  then be limited to `--allow-unauthenticated` on a loopback host.
- Tool errors from platform calls now carry the platform's error message, not the exception text. Connection failures
  return "Could not reach the platform".
- `delete_workspace` is no longer registered by default, on every transport (including stdio, e.g. via `.mcp.json`).
  Clients that relied on it must start the server with `--enable-destructive-tools`.
- `--transport streamable-http` refuses to start without `--per-caller-auth` or `NHX_MCP_AUTH_TOKEN`. Use
  `--allow-unauthenticated` on a loopback host for local debugging.
- `--allow-unauthenticated` is rejected on stdio and when `NHX_MCP_AUTH_TOKEN` is set, instead of being ignored.

### Manually Interact with Server

MCP uses stdio transport, so curl won't work directly. Use the MCP Inspector to interact with the server:

```bash
# Install globally
npm install -g @modelcontextprotocol/inspector

# Invoke with the server (set NHX_BASE_URL to your NeMo Helix instance)
NHX_BASE_URL=http://localhost:8080 npx @modelcontextprotocol/inspector uv run nemo-mcp
```

This brings up both the server and the inspector and launches it in your default browser. Then go to:
**Tools → List Tools → pick your tool → Run Tool!**

Try `list_workspaces` as a starting point.

### Configuration

The server uses NeMo SDK configuration:

- **`NHX_BASE_URL`**: URL of your NeMo Helix instance (e.g., `http://localhost:8080`)
- Other environment variables as needed
- Config file (`~/.config/nhx/config.yaml`)
- Command-line flags

## Architecture

```
┌─────────────────────────────────────┐
│            AI Assistant             │
└─────────────────┬───────────────────┘
                  │ MCP Protocol
                  ▼
┌─────────────────────────────────────┐
│       NeMo MCP Server (Core)        │
│  ┌──────────────────────────────┐   │
│  │   Core Tools                 │   │
│  │   - list_workspaces          │   │
│  │   - (more coming soon)       │   │
│  └──────────────────────────────┘   │
│                                     │
│  Uses: nhx.common.mcp utilities     │
└─────────────────┬───────────────────┘
                  │
                  ▼
┌─────────────────────────────────────┐
│   NeMo Helix Python SDK     │
└─────────────────┬───────────────────┘
                  │
                  ▼
┌─────────────────────────────────────┐
│   NeMo Helix API   │
└─────────────────────────────────────┘
```

### V2 Architecture Alignment

This service follows NeMo Helix v2 patterns:

- **Location**: `services/core/mcp/` (core infrastructure service)
- **Namespace**: `nhx.core.mcp` (follows v2 naming)
- **Shared Utilities**: Uses `nhx.common.mcp` for client factory and error handling
- **Dependencies**: Workspace-scoped dependencies via `uv`

Future expansion will support mounting service-specific MCP servers from:

- `nhx.guardrails.mcp`
- `nemo_customizer` plugin MCP tools (when enabled)
- etc.

## Development

### Run Tests

Unit tests cover the HTTP authentication, the CLI startup rules and the destructive-tool gate. They run in-process and need no platform:

```bash
uv run --frozen pytest services/core/mcp/tests/unit -q
```

Manual integration test verifies the MCP server correctly connects to NeMo Helix. NeMo Helix must be running locally:

```bash
# Start platform (core services)
NHX_CONFIG_FILE_PATH=e2e/configs/docker_in_memory.yaml \
  uv run nemo-helix run --service-group core

# Run integration tests
NHX_BASE_URL=http://localhost:8080 \
  uv run pytest services/core/mcp/tests/integration/smoke_test.py -v
```

### Code Quality

```bash
# Lint
uv run ruff check services/core/mcp

# Type check
uv run --frozen --extra cpu ty check services/core/mcp

# Format
uv run ruff format services/core/mcp
```

## Roadmap

**Phase 1: Core Foundation** (Current)

- ✅ `list_workspaces()` - Workspace discovery
- 🔄 `list_models()` - Model discovery
- 🔄 `get_job_status()` - Universal job monitoring
- 🔄 Additional core tools

**Future Phases**:

- Phase 2: Evals service MCP
- Phase 3: Data Designer service MCP
- Phase 4: Customization service MCP
- Phase 5: Guardrails & Inference service MCPs

## Contributing

When adding new tools:

1. **Use shared utilities**: Import from `nhx.common.mcp`
2. **Follow error handling patterns**: Use `format_error_response()`
3. **Document tools clearly**: Agents need clear descriptions
4. **Add tests**: Integration tests in `tests/integration/`
5. **Consider agent UX**: Tools should be discoverable and self-documenting

Example:

```python
from nhx.common.mcp import create_nemo_client, format_error_response

@server.tool(description="Clear, concise description for agents")
async def my_tool(param: str) -> dict[str, Any]:
    """
    Detailed docstring explaining what this tool does.

    Args:
        param: Description of parameter

    Returns:
        Dictionary with success and data fields
    """
    try:
        result = await nemo_client.some_operation(param)
        return {"success": True, "data": result}
    except Exception as e:
        return format_error_response(e)
```

## References

- [MCP Specification](https://modelcontextprotocol.io/specification/2025-11-25)
- [FastMCP Documentation](https://gofastmcp.com/)
- [NeMo Helix Docs](https://docs.nvidia.com/nemo-helix)
