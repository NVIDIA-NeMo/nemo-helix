# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""CLI context for the NeMo CLI."""

from __future__ import annotations

import logging
import os
import typing
from dataclasses import dataclass, field

import httpx
import typer
from nemo_helix_plugin.client.client import AsyncNemoClient, NemoClient

from nemo_helix_ext.cli.core.types import ListOutputFormat as OutputFormat
from nemo_helix_ext.cli.core.types import TimestampFormat

if typing.TYPE_CHECKING:
    from nemo_helix_ext.config.config import ConfigParams, Context
    from nemo_helix_ext.quickstart import QuickstartConfig

TypedClientT = typing.TypeVar("TypedClientT", bound=NemoClient)
AsyncTypedClientT = typing.TypeVar("AsyncTypedClientT", bound=AsyncNemoClient)

logger = logging.getLogger("nemo_helix_ext.cli")


@dataclass
class CLIContext:
    """
    Context object stored in typer.Context.obj for command access.

    Holds CLI overrides (via ConfigParams) and lazy-loads SDK config.
    Priority resolution is handled by SDK Config: CLI > env_var > config file > default.

    ``get_client()`` returns a :class:`~nemo_helix_plugin.client.client.NemoClient`
    sharing the CLI's auth and transport; commands derive service clients from it
    with :meth:`typed_client` (for example ``state.typed_client(SecretsClient)``).
    """

    # CLI overrides passed to SDK Config.load()
    overrides: ConfigParams = field(default_factory=dict)

    # Verbosity (CLI-specific, not in ConfigParams)
    verbosity: int = 0

    # Lazy-loaded SDK context
    _sdk_context: Context | None = field(default=None, repr=False)

    # Lazy-created client
    _client: NemoClient | None = field(default=None, repr=False)

    # Lazy-created async client
    _async_client: AsyncNemoClient | None = field(default=None, repr=False)

    # Additional settings loaded at startup
    quickstart_config: QuickstartConfig | None = None

    def get_sdk_context(self) -> Context:
        """
        Lazy-load SDK config with CLI overrides.

        Returns:
            Resolved Context from SDK Config.
        """
        if self._sdk_context is None:
            from nemo_helix_ext.config.config import get_context

            try:
                self._sdk_context = get_context(overrides=self.overrides)
            except ValueError as e:
                typer.echo(f"Error: {e}", err=True)
                raise typer.Exit(code=1)
        return self._sdk_context

    def reset_sdk_context(self) -> None:
        self._sdk_context = None

    def _context_exists_in_config_file(self, context_name: str) -> bool:
        from nemo_helix_ext.config.config import Config

        try:
            config = Config.load(overrides=self.overrides)
        except FileNotFoundError:
            return False

        return any(ctx.name == context_name for ctx in config.get_config_file().contexts)

    def _client_auth_config(self, ctx: Context) -> dict[str, object]:
        from nemo_helix_plugin.client.constants import WORKLOAD_IDENTITY_TOKEN_FILE_ENVVAR

        from nemo_helix_ext.config.config import Config
        from nemo_helix_ext.config.models import OAuthUser

        if self.overrides.get("access_token") is not None or Config.runtime_access_token_source_label():
            return ctx.user.get_client_config() if ctx.user else {}

        if os.environ.get(WORKLOAD_IDENTITY_TOKEN_FILE_ENVVAR):
            return {}

        if isinstance(ctx.user, OAuthUser) and self._context_exists_in_config_file(ctx.context_name):
            return {"context_name": ctx.context_name}

        return ctx.user.get_client_config() if ctx.user else {}

    def get_client(self, timeout: float | httpx.Timeout | None = None) -> NemoClient:
        """
        Get or create the NeMo Helix client.

        Args:
            timeout: Optional request timeout. ``None`` defers to the SDK constructor defaults.

        Returns:
            Initialized NemoClient sharing the CLI's configured auth
        """
        if self._client is None:
            from nemo_helix_ext.client.bootstrap import build_direct_nemo_client, build_nemo_client

            ctx = self.get_sdk_context()
            base_url = str(ctx.cluster.base_url)
            logger.debug(f"Creating NemoClient with base_url={base_url}, workspace={ctx.workspace}, timeout={timeout}")

            auth_config = self._client_auth_config(ctx)
            if self._requires_bootstrap(auth_config):
                self._client = build_nemo_client(
                    base_url=base_url,
                    context_name=typing.cast("str | None", auth_config.get("context_name")),
                    workspace=ctx.workspace,
                    timeout=timeout,
                )
            else:
                self._client = build_direct_nemo_client(
                    base_url=base_url,
                    workspace=ctx.workspace,
                    default_headers=typing.cast("dict[str, str] | None", auth_config.get("default_headers")),
                    timeout=timeout,
                    certificate_authority=ctx.cluster.certificate_authority,
                )
        return self._client

    def get_http_client(self) -> httpx.Client:
        """Return the CLI context's shared sync HTTP transport."""
        return self.get_client()._client

    def get_http_headers(
        self, headers: typing.Mapping[str, str] | None = None, *, url: str | None = None
    ) -> dict[str, str] | None:
        """Return request headers resolved from the CLI context's shared client."""
        return self.get_client().request_headers(headers, url=url)

    def get_async_client(self, timeout: float | httpx.Timeout | None = None) -> AsyncNemoClient:
        """
        Get or create the async NeMo Helix client.

        Args:
            timeout: Optional request timeout. ``None`` defers to the SDK constructor defaults.

        Returns:
            Initialized AsyncNemoClient sharing the CLI's configured auth
        """
        if self._async_client is None:
            from nemo_helix_ext.client.bootstrap import build_async_nemo_client, build_direct_async_nemo_client

            ctx = self.get_sdk_context()
            base_url = str(ctx.cluster.base_url)
            logger.debug(
                f"Creating AsyncNemoClient with base_url={base_url}, workspace={ctx.workspace}, timeout={timeout}"
            )

            auth_config = self._client_auth_config(ctx)
            if self._requires_bootstrap(auth_config):
                self._async_client = build_async_nemo_client(
                    base_url=base_url,
                    context_name=typing.cast("str | None", auth_config.get("context_name")),
                    workspace=ctx.workspace,
                    timeout=timeout,
                )
            else:
                self._async_client = build_direct_async_nemo_client(
                    base_url=base_url,
                    workspace=ctx.workspace,
                    default_headers=typing.cast("dict[str, str] | None", auth_config.get("default_headers")),
                    timeout=timeout,
                    certificate_authority=ctx.cluster.certificate_authority,
                )
        return self._async_client

    @staticmethod
    def _requires_bootstrap(auth_config: dict[str, object]) -> bool:
        """Return whether the client must go through the config/OIDC bootstrap.

        A stored OAuth context needs the refreshing token provider, and a
        workload identity token file needs the token-exchange provider. Static
        headers (API key or explicit access token) and no-auth use direct mode.
        """
        from nemo_helix_plugin.client.constants import WORKLOAD_IDENTITY_TOKEN_FILE_ENVVAR

        if "context_name" in auth_config:
            return True
        return "default_headers" not in auth_config and bool(os.environ.get(WORKLOAD_IDENTITY_TOKEN_FILE_ENVVAR))

    def typed_client(
        self, client_cls: type[TypedClientT], timeout: float | httpx.Timeout | None = None
    ) -> TypedClientT:
        """Return a service client of *client_cls* sharing the CLI client's transport and auth."""
        return client_cls.from_client(self.get_client(timeout=timeout))

    def async_typed_client(
        self,
        client_cls: type[AsyncTypedClientT],
        timeout: float | httpx.Timeout | None = None,
    ) -> AsyncTypedClientT:
        """Async twin of :meth:`typed_client`."""
        return client_cls.from_client(self.get_async_client(timeout=timeout))

    def get_workspace(self) -> str | None:
        """Return the configured default workspace, if any."""
        try:
            return self.get_sdk_context().workspace
        except Exception:
            return None

    def get_output_format(
        self,
        override: OutputFormat | None = None,
        *,
        apply_non_tty_default: bool = True,
    ) -> OutputFormat:
        """Get effective output format.

        Resolution order:
            1. Explicit command override (e.g. ``-f json``)
            2. Global ``nemo --output-format`` flag
            3. SDK context preference (default ``table``)
            4. Non-TTY override (only when ``apply_non_tty_default=True``): when
               step 3 gives ``table`` and stdout is not a TTY
               (pipe, redirect, agent stdin), prefer ``json`` so callers parsing
               the output get structured data instead of box-drawing characters.

        Set ``apply_non_tty_default=False`` from commands whose output is not a
        structured table (e.g. ``chat`` streams plain conversational text and
        picks its own JSON shape; the table-vs-json heuristic does not apply).
        """
        if override is not None:
            return override

        from nemo_helix_ext.cli.core.api import is_tty

        resolved = self._preferred_output_format()
        explicit = self.overrides.get("output_format") is not None
        if apply_non_tty_default and not explicit and resolved == "table" and not is_tty():
            return "json"
        return resolved

    def _preferred_output_format(self) -> OutputFormat:
        """Return the selected context's output format preference, or a default when none resolves.

        Choosing a format must not require a usable context: ``nemo config view
        --all-contexts`` has to work when no current context is selected. Without
        one, the global ``--output-format`` still applies, otherwise ``table``.
        Commands that need a client still fail when they resolve the SDK context.
        """
        if self._sdk_context is None:
            from nemo_helix_ext.config.config import get_context

            try:
                self._sdk_context = get_context(overrides=self.overrides)
            except ValueError:
                return self.overrides.get("output_format") or "table"
        return self._sdk_context.preferences.output_format

    def get_timestamp_format(self, override: TimestampFormat | None = None) -> TimestampFormat:
        """Get effective timestamp format (command override > SDK context)."""
        if override is not None:
            return override
        return self.get_sdk_context().preferences.timestamp_format

    def get_no_truncate(self, override: bool | None = None) -> bool:
        """Get effective no_truncate setting (command override > SDK context)."""
        if override is not None:
            return override
        return not self.get_sdk_context().preferences.truncate

    def get_base_url(self, default: str | None = None) -> str | None:
        """Get effective base URL."""
        try:
            return str(self.get_sdk_context().cluster.base_url)
        except Exception:
            return default

    def get_job_telemetry_custom_fields(self) -> dict[str, object]:
        """Return anonymous telemetry custom fields for jobs created by this CLI invocation."""
        try:
            from nemo_helix_plugin.jobs.telemetry import build_job_telemetry_custom_fields

            from nemo_helix_ext.cli.telemetry.emit import telemetry_opted_in
            from nemo_helix_ext.cli.telemetry.session import get_session_id

            if not telemetry_opted_in():
                return {}
            return build_job_telemetry_custom_fields(get_session_id())
        except Exception:
            logger.debug("Failed to resolve job telemetry custom fields", exc_info=True)
            return {}
