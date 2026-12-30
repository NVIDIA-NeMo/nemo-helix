# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Auth service implementation."""

import asyncio
import contextlib
import logging
from typing import ClassVar, List, Optional

import nhx.core.auth.api.v2.access_keys.endpoints as access_keys
import nhx.core.auth.api.v2.authenticate as authenticate
from fastapi import FastAPI
from jwt import InvalidTokenError
from nhx.common.auth.access_keys import get_platform_signing_key
from nhx.common.config import get_service_config
from nhx.common.service import RouterConfig, Service
from nhx.core.auth.api.v2 import workload_token_exchange
from nhx.core.auth.api.v2.bundle import endpoints as bundle
from nhx.core.auth.api.v2.discovery import endpoints as discovery
from nhx.core.auth.api.v2.iam import endpoints as iam
from nhx.core.auth.app.embedded_pdp.data import apply_embedded_policy_document
from nhx.core.auth.app.embedded_pdp.engine import close_go_policy, get_policy
from nhx.core.auth.app.embedded_pdp.policy_wasm import ensure_embedded_policy_wasm
from nhx.core.auth.config import AuthServiceConfig
from nhx.core.auth.oidc_broker import routes as oidc_broker
from nhx.core.entities.app.repository import dispose_async_engine

logger = logging.getLogger(__name__)


# How long shutdown waits for an in-flight policy refresh before cancelling it.
_REFRESH_STOP_TIMEOUT_SECONDS = 10.0


class AuthService(Service[AuthServiceConfig]):
    """Authentication and Authorization service for NeMo Helix."""

    dependencies: ClassVar[List[str]] = ["entities"]

    def __init__(self):
        """Initialize the auth service."""
        super().__init__(name="auth", module_name="nhx.core.auth")
        self._refresh_task: Optional[asyncio.Task[None]] = None
        self._refresh_stop = asyncio.Event()
        self._policy_refresh_healthy: bool = False
        self._workload_token_exchange = workload_token_exchange.WorkloadTokenExchangeService()

    def get_routers(self) -> List[RouterConfig]:
        """Return routers for the auth service."""
        config = get_service_config(AuthServiceConfig)
        routers = [
            RouterConfig(iam.router, tag="IAM", description="Identity and Access Management endpoints"),
            RouterConfig(bundle.router, tag="Bundle", description="OPA bundle endpoints"),
            RouterConfig(discovery.router, tag="Discovery", description="Platform configuration discovery endpoints"),
            RouterConfig(
                authenticate.router, tag="Authentication", description="Bearer token authentication endpoints"
            ),
            RouterConfig(access_keys.router, tag="Scoped Access Keys", description="Scoped Access Key endpoints"),
            RouterConfig(
                oidc_broker.router,
                tag="Authentication",
                description="OIDC server-side login broker",
            ),
            RouterConfig(
                workload_token_exchange.router,
                tag="Workload Identity",
                description="Workload identity token exchange endpoints",
            ),
        ]

        if not config.direct_bearer_ingress:
            routers.append(
                RouterConfig(authenticate.callout_router, tag="Authentication", description="Gateway callouts")
            )

        # Only register authz routes when auth is enabled and using embedded policy engine
        if config.enabled and config.policy_decision_point_provider == "embedded":
            from nhx.core.auth.api.v2.authz import endpoints as authz

            routers.append(RouterConfig(authz.router, tag="Authorization", description="Policy evaluation endpoints"))

        return routers

    def configure_app(self, app: FastAPI) -> None:
        workload_token_exchange.set_workload_token_exchange_for_app(app, self._workload_token_exchange)

    async def on_startup(self) -> None:
        """Initialize the auth service on startup."""
        config = get_service_config(AuthServiceConfig)
        if not config.enabled:
            logger.info("Auth disabled - skipping embedded policy engine initialization")
            return
        if config.oidc.user_token_signing_enabled:
            try:
                await get_platform_signing_key(config)
            except RuntimeError as exc:
                raise RuntimeError(
                    "OIDC user token signing requires a usable RSA key at auth.token_signing.private_key_file"
                ) from exc
        self.configure_app(self.app)
        try:
            await self._workload_token_exchange.initialize_kubernetes_subject_issuer(config)
        except InvalidTokenError as exc:
            logger.warning("Kubernetes workload issuer discovery failed at startup: %s", exc)
        if config.policy_decision_point_provider == "embedded":
            if config.embedded_pdp_backend == "go-opa":
                # Load the optional library and compile the packaged Rego before startup succeeds.
                await asyncio.to_thread(get_policy)
            else:
                ensure_embedded_policy_wasm(auto_build=config.embedded_pdp_auto_build_wasm)

    async def _start_refresh_loop(self) -> asyncio.Task:
        """Start background task to periodically refresh policy data."""
        config = self.service_config
        # Config should usually be set, but if not, use a default of 30 seconds
        refresh_interval = config.policy_data_refresh_interval if config else 30

        logger.info("Starting auth policy data refresh loop")

        async def wait_for_next_refresh() -> None:
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self._refresh_stop.wait(), timeout=float(refresh_interval))

        async def refresh_loop():
            while not self._refresh_stop.is_set():
                try:
                    logger.debug("Refreshing auth policy data")
                    # The DB read doesn't call the PDP, so even cold startup needs
                    # just one build/publication, with no static bootstrap pass.
                    data = await apply_embedded_policy_document()
                    self._policy_refresh_healthy = True
                    principals_count = len(data.get("authz", {}).get("principals", {}))
                    logger.debug("Policy data refreshed (principals: %d)", principals_count)
                    await wait_for_next_refresh()
                except asyncio.CancelledError:
                    break
                except Exception:
                    logger.exception(
                        "Policy data refresh failed. Will retry in %ss",
                        refresh_interval,
                    )
                    self._policy_refresh_healthy = False
                    await wait_for_next_refresh()

        self._refresh_stop.clear()
        refresh_task = asyncio.create_task(refresh_loop())
        logger.info("Policy data refresh loop started (interval=%ds)", refresh_interval)
        return refresh_task

    async def startup(self) -> None:
        """Background startup task - load policy after entities is ready. Role bindings are seeded by platform-seed."""
        config = get_service_config(AuthServiceConfig)

        # Skip if auth is disabled or not using embedded provider
        if not config.enabled:
            logger.info("Auth not enabled, skipping initialization")
            return

        if config.policy_decision_point_provider != "embedded":
            logger.info("Not using embedded auth policy engine, skipping initialization")
            return

        self._refresh_task = await self._start_refresh_loop()

    async def is_ready(self) -> bool:
        """Return True if healthy. When auth and embedded PDP are enabled, depends on policy refresh success."""
        config = get_service_config(AuthServiceConfig)
        if not config.enabled or config.policy_decision_point_provider != "embedded":
            return True
        return self._policy_refresh_healthy

    async def on_shutdown(self) -> None:
        """Cleanup on service shutdown."""
        config = get_service_config(AuthServiceConfig)
        if config.enabled and config.policy_decision_point_provider == "embedded":
            if self._refresh_task and not self._refresh_task.done():
                # Let an in-flight refresh finish: cancelling it mid-request cancels the entity
                # store query it is waiting on, and SQLAlchemy cannot reliably return a connection
                # whose cleanup is itself cancelled.
                self._refresh_stop.set()
                try:
                    await asyncio.wait_for(asyncio.shield(self._refresh_task), timeout=_REFRESH_STOP_TIMEOUT_SECONDS)
                except TimeoutError:
                    self._refresh_task.cancel()
                    with contextlib.suppress(asyncio.CancelledError):
                        await self._refresh_task
            self._refresh_task = None
            if config.embedded_pdp_backend == "go-opa":
                await asyncio.to_thread(close_go_policy)
            logger.info("Policy data refresh loop stopped")
        # Account resolution may lazily create an entities engine on this loop.
        await dispose_async_engine()
        await super().on_shutdown()
