<!-- SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved. -->
<!-- SPDX-License-Identifier: Apache-2.0 -->

# NeMo Helix Common MCP Utilities

Shared utilities for building Model Context Protocol (MCP) servers within the NeMo Helix.

## Overview

This module provides common functionality used across all MCP servers in the platform, ensuring consistency in client creation, error handling, and response formatting. These utilities enable the hybrid MCP architecture where service teams can build their own MCP servers while maintaining a cohesive user experience.

## Purpose

When multiple MCP servers exist across the platform:

```
services/core/mcp/              # Core infrastructure tools
services/guardrails/mcp/        # Guardrails-specific tools
plugins/nemo-customizer/        # Customization plugin (router + contributor discovery)
```

These shared utilities ensure:

- ✅ **Consistent client configuration** across all servers
- ✅ **Standardized error responses** for AI agents
- ✅ **Single source of truth** for common patterns
- ✅ **Reduced code duplication** across service teams
- ✅ **Easier maintenance** and evolution

## Modules

### `error_handling.py`

Formats tool responses and errors consistently across all MCP servers.

**Functions**:

#### `format_error_response(error: Exception) -> dict[str, Any]`

Converts exceptions into standardized error responses with automatic logging.

**Returns**:

```python
{
    "success": False,
    "error": {
        "code": "ConnectionError",
        "message": "Could not reach the platform",
        "hint": "Check the MCP server logs for details, then retry after fixing the request or platform state.",
        "retryable": True
    }
}
```

**Example Usage**:

```python
from nhx.common.mcp import format_error_response

@server.tool()
async def deploy_model(model_id: str) -> dict[str, Any]:
    try:
        result = await nemo_client.models.deploy(model_id)
        return {
            "success": True,
            "deployment_id": result.id,
            "status": result.status
        }
    except Exception as e:
        # Logs error with stack trace + returns formatted response
        return format_error_response(e)
```

**Why Use This Pattern**:

- AI agents can reliably check `success` field
- Consistent structured `error.code`, `error.message`, `error.hint`, and `error.retryable` across all tools
- Automatic error logging with stack traces
- Easy to add richer retry hints or sanitization
- Success responses manually constructed with explicit fields

Platform 4xx errors return the platform's own message (`error.message`, up to 500 characters). Other platform errors
return "Platform request failed (HTTP <status>)", so gateway error pages are not passed on. Connection failures return
"Could not reach the platform".

### `caller_client.py`

#### `as_caller(client: AsyncNemoClient, token: str, *, retry=DEFAULT_RETRY_POLICY) -> AsyncNemoClient`

Returns a client that shares `client`'s transport and authenticates only with `token`. Identity headers and credentials
on `client` (`X-NHX-Principal-*`, `X-NHX-Actor-*`, `X-NHX-Subject-*`, `X-NHX-Scopes`, `Authorization`) are dropped, so
the platform sees the caller, not the server. It raises `ValueError` if the shared HTTP client carries identity headers
itself, and the client's `workspace` and `timeout` are not carried over.

An MCP server mounted on `nemo-mcp` must take a per-call client provider built with `as_caller`, like
`workspaces_client_for` in `services/core/entities/src/nhx/core/entities/mcp/server.py`. One that builds its own client
from `get_async_nemo_client` acts as the MCP server, even under `--per-caller-auth`.

```python
from nemo_helix_plugin.workspaces.client import AsyncWorkspacesClient
from nhx.common.mcp.caller_client import as_caller

workspaces = AsyncWorkspacesClient.from_client(as_caller(server_client, caller_token))
```

---

## Usage Pattern

All MCP servers should follow this pattern:

```python
# In any MCP server (e.g., services/core/entities/src/nhx/core/entities/mcp/server.py)
from fastmcp import FastMCP
from nemo_helix_plugin.models.client import AsyncModelsClient
from nhx.common.client_factory import get_async_nemo_client
from nhx.common.mcp import format_error_response

def create_server(base_url: str | None = None) -> FastMCP:
    """Create MCP server with tools."""
    server = FastMCP("Service Name")

    # Use the shared typed-client factory (same as REST services)
    models_client = AsyncModelsClient.from_client(get_async_nemo_client(base_url=base_url))

    @server.tool(description="Tool description for AI agents")
    async def my_tool(param: str) -> dict[str, Any]:
        """
        Tool documentation.

        Args:
            param: Parameter description

        Returns:
            Dictionary with success and result data
        """
        try:
            result = await models_client.get_model(name=param)
            return {
                "success": True,
                "result": result,
                "additional_field": "value"
            }
        except Exception as e:
            # Use shared error formatter
            return format_error_response(e)

    return server
```

## Benefits for Distributed Development

### For Service Teams

When service teams build their own MCP servers:

```python
# services/guardrails/src/nhx/guardrails/mcp/server.py
from fastmcp import FastMCP
from nemo_helix_plugin.guardrail.client import GuardrailClient
from nemo_helix_plugin.guardrail.types import CreateGuardrailConfigRequest
from nhx.common.client_factory import get_nemo_client
from nhx.common.mcp import format_error_response

guardrails = FastMCP("NeMo Guardrails")
client = GuardrailClient.from_client(get_nemo_client())

@guardrails.tool()
async def create_guardrail_config(config: dict[str, object]):
    """Create a guardrail config from a CreateGuardrailConfigRequest payload.

    The payload must include required fields such as name, along with the
    guardrail rules and any other supported config options.
    """
    try:
        result = client.create_guardrail_config(
            body=CreateGuardrailConfigRequest.model_validate(config),
        ).data()
        return {"success": True, "config_id": result.id}
    except Exception as e:
        return format_error_response(e)
```

**Benefits**:

- Use the same typed-client factory as REST services (consistency across platform)
- No need to duplicate client creation logic
- Automatic consistency with other MCP servers
- Focus on domain-specific tool logic
- Inherit improvements to shared utilities

### For Platform Team

When aggregating multiple service MCP servers:

```python
# services/core/mcp/src/nhx/core/mcp/server.py
from nhx.guardrails.mcp.server import guardrails

platform = FastMCP("NeMo Helix")
platform.mount(guardrails)  # All tools use same patterns
```

**Benefits**:

- Unified experience across all mounted servers
- Agents see consistent error formats
- All servers follow same configuration patterns
- Easy to add cross-cutting concerns (auth, rate limiting, metrics)

## Evolution & Maintenance

### Adding New Features

MCP servers use `nhx.common.client_factory.get_nemo_client()` / `get_async_nemo_client()` for typed client creation, which is the same factory used by REST services. This ensures:

- **Consistency**: MCP and REST services use identical client configuration
- **Centralized updates**: Changes to the client factory benefit both MCP and REST
- **Auth support**: Automatic service principal auth via `as_service` parameter
- **Test injection**: HTTP client injection for testing (same as REST services)

See `packages/nhx_common/src/nhx/common/client_factory.py` for the factory implementation and configuration options.

### Adding Error Enhancements

**Example**: Add error codes for agents

```python
# nhx/common/mcp/error_handling.py
def format_error_response(error: Exception) -> dict[str, Any]:
    logger.error(f"Error in MCP tool: {error}", exc_info=True)

    return {
        "success": False,
        "error": {
            "code": type(error).__name__,
            "message": str(error),  # for non-platform errors only; see format_error_response
            "hint": "Check the MCP server logs for details, then retry after fixing the request or platform state.",
            "retryable": isinstance(error, (ConnectionError, TimeoutError)),
        }
    }
```

All tools instantly provide better error information to agents.

## Future Utilities

Potential additions to this module:

- **Rate limiting decorators** - Throttle tool calls per agent
- **Metrics collection** - Track tool usage across servers
- **Caching utilities** - Cache expensive platform calls
- **Validation helpers** - Common parameter validation patterns
- **Authentication decorators** - Workspace/role-based access control

See also the devjournal [architecture/devjournal/3294-devjournal-MCP-services.md](../../../../../../architecture/devjournal/3294-devjournal-MCP-services.md) for more details on how we arrived at these decisions and future plans.

---

*Last updated: 2026-01-21*
