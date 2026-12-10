# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Authorization API endpoints using embedded WASM policy evaluation."""

import logging
import re
from typing import Any

from fastapi import APIRouter, HTTPException, Path
from nemo_helix_plugin.community_plugins.callback_identity import PLUGIN_PRINCIPAL_PREFIX
from nemo_helix_plugin.iam.types import AuthzErrorResponse, AuthzRequest, AuthzResponse
from nhx.common.auth.permissions import ALL_WORKSPACES
from nhx.common.config import get_service_config
from nhx.core.auth.app.account_resolution import (
    AccountResolutionError,
    ServicePrincipalNotAllowedError,
    resolve_authz_account_context,
)
from nhx.core.auth.app.embedded_pdp import (
    PolicyEngineError,
    evaluate,
    get_published_policy_version,
    get_valid_entrypoints,
    load_policy_data,
    refresh_workspace_role_bindings,
    validate_entrypoint,
)
from nhx.core.auth.config import AuthServiceConfig

router = APIRouter(tags=["Authorization"])
logger = logging.getLogger(__name__)

_DECISION_KEYS = {"allow": "allowed", "has_permissions": "allowed", "has_role": "has_role"}
# Anchored HF routes come first: their workspace is the route segment, and a
# later "/v2/workspaces/" inside the file path must not take precedence.
_PATH_WORKSPACE_PATTERNS = (
    re.compile(r"^/apis/files/v2/hf/api/models/([^/?#]+)/[^/?#]+"),
    re.compile(r"^/apis/files/v2/hf/([^/?#]+)/[^/?#]+/resolve/"),
    re.compile(r"/v2/workspaces/([^/?#]+)"),
)


def _denied_workspace(entrypoint: str, policy_input: dict[str, Any], result: dict[str, Any]) -> str | None:
    """Return the workspace a denied decision was about, or None if it was allowed or unscoped."""
    decision_key = _DECISION_KEYS.get(entrypoint)
    if decision_key is None or result.get(decision_key):
        return None
    workspace = policy_input.get("workspace")
    if not isinstance(workspace, str):
        path = policy_input.get("path")
        workspace = None
        if isinstance(path, str):
            for pattern in _PATH_WORKSPACE_PATTERNS:
                if (match := pattern.search(path)) is not None:
                    workspace = match.group(1)
                    break
    if not workspace or workspace in (ALL_WORKSPACES, "*"):
        return None
    return workspace


@router.post(
    "/v2/authz/{entrypoint}",
    response_model=AuthzResponse,
    responses={
        400: {"model": AuthzErrorResponse, "description": "Invalid entrypoint"},
        500: {"description": "Policy evaluation error"},
    },
    summary="Evaluate authorization policy",
    description="""
Evaluate an authorization policy entrypoint with the provided input.

**Supported entrypoints:**

- `allow` - Main request authorization (checks permissions, scopes, path)
- `has_permissions` - Check if principal has specific permissions in a workspace
- `has_role` - Check if principal has a specific role in a workspace

**Example request for `allow`:**
```json
{
  "input": {
    "principal_id": "user@example.com",
    "method": "GET",
    "path": "/v2/workspaces/my-workspace/models"
  }
}
```

**Example request for `has_permissions`:**
```json
{
  "input": {
    "principal_id": "user@example.com",
    "workspace": "my-workspace",
    "permissions": ["models.read"]
  }
}
```
""",
)
async def evaluate_policy(
    request: AuthzRequest,
    entrypoint: str = Path(
        ...,
        description="Policy entrypoint to evaluate",
        examples=["allow", "has_permissions", "has_role"],
    ),
) -> AuthzResponse:
    """Evaluate an authorization policy entrypoint."""
    if not validate_entrypoint(entrypoint):
        raise HTTPException(
            status_code=400,
            detail={
                "error": f"Invalid entrypoint: {entrypoint}",
                "valid_entrypoints": get_valid_entrypoints(),
            },
        )

    try:
        # If bundle_cache_seconds is 0, refresh policy data before each evaluation.
        # This enables instant permission changes in tests without waiting for propagation.
        config = get_service_config(AuthServiceConfig)
        if config.bundle_cache_seconds == 0 and not await load_policy_data():
            raise HTTPException(status_code=503, detail="Authorization policy data unavailable")

        account_context = await resolve_authz_account_context(request.input, config)
        enriched_input = {**request.input, **account_context.to_policy_fields()}

        evaluated_version = get_published_policy_version()
        result = evaluate(entrypoint, enriched_input)
        if config.deny_refresh_enabled and config.bundle_cache_seconds != 0:
            workspace = _denied_workspace(entrypoint, request.input, result)
            if workspace is not None:
                refreshed = await refresh_workspace_role_bindings(
                    workspace, min_interval_seconds=config.deny_refresh_min_interval_seconds
                )
                if refreshed or get_published_policy_version() != evaluated_version:
                    result = evaluate(entrypoint, enriched_input)
        actor = enriched_input.get("principal_id")
        if (
            config.bundle_cache_seconds != 0
            and isinstance(actor, str)
            and actor.startswith(PLUGIN_PRINCIPAL_PREFIX)
            and (result.get("allowed") is True or result.get("allowed_workspaces"))
        ):
            # A cached denial is safe. A cached allow may predate disabling or
            # uninstalling the registration, even while the JWT is still valid.
            if not await load_policy_data():
                raise HTTPException(status_code=503, detail="Plugin callback policy unavailable")
            result = evaluate(entrypoint, enriched_input)
        return AuthzResponse(result={**result, **account_context.to_policy_fields()})

    except ServicePrincipalNotAllowedError as e:
        logger.warning("Service principal resolution failed closed: %s", e)
        if entrypoint == "allow":
            return AuthzResponse(
                result={
                    "allowed": False,
                    "reason": "service_principal_not_allowed",
                    "headers": {"X-NHX-Authorized": "false"},
                }
            )
        raise HTTPException(status_code=403, detail=str(e)) from e
    except AccountResolutionError as e:
        logger.warning("Account resolution failed: %s", e)
        raise HTTPException(status_code=403, detail=str(e)) from e

    except PolicyEngineError as e:
        logger.error("Policy engine error: %s", e)
        raise HTTPException(status_code=500, detail=str(e))
