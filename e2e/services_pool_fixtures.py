# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Reusable pytest fixtures backed by the E2E services pool."""

import os
from collections import deque
from collections.abc import Iterator, Mapping
from pathlib import Path

import httpx
import pytest
from _pytest.reports import TestReport
from nemo_helix_plugin.client.auth import StaticToken, TokenProvider, TokenProviderAuth
from nemo_helix_plugin.client.client import DEFAULT_TIMEOUT, NemoClient
from nemo_helix_plugin.client.tls import httpx_tls_config_from_env
from nemo_helix_plugin.client.types import RetryPolicy

from e2e.services_pool import E2EServicesPool, RunningServices, admin_headers

_services_pool_manager_key = pytest.StashKey[E2EServicesPool]()
_services_log_key = pytest.StashKey[dict[str, Path] | Path]()

_TAIL_LINES_ON_FAILURE = 100

# Fixtures that lease a pooled platform. ``client``, ``nemo_run`` and the notebooks'
# ``nhx_base_url`` reach the pool through ``request.getfixturevalue``, so they are not
# in a test's static closure of ``_services_instance`` and have to be listed by name.
_POOL_FIXTURES = frozenset(
    {"_services_instance", "_services", "services_pool_client", "client", "nemo_run", "nhx_base_url"}
)


def _read_services_log_tail(log_path: Path) -> list[str]:
    with log_path.open() as log_file:
        return list(deque(log_file, maxlen=_TAIL_LINES_ON_FAILURE))


def configure_services_pool(config: pytest.Config, *, configure_mock_provider: bool = True) -> None:
    """Initialize the shared service-pool manager for a pytest session."""
    if configure_mock_provider:
        os.environ.setdefault("NHX_INFERENCE_GATEWAY_MOCK_PROVIDER_PREFIX", "igw-mock-")

        from nemo_helix_plugin.config import Configuration

        Configuration.clear_cache()
    if config.stash.get(_services_pool_manager_key, None) is None:
        config.stash[_services_pool_manager_key] = E2EServicesPool()


def register_services_pool_items(config: pytest.Config, items: list[pytest.Item]) -> None:
    """Register collected modules that may use the service pool.

    Also assigns each test an ``xdist_group`` for ``pytest -n N --dist loadgroup``.
    Tests that lease a pooled platform share one group per pool, so each pool, with
    its data directory and Docker resource scope, runs on exactly one worker. Other
    tests are grouped by module. ``--dist load`` ignores the groups: there, Docker
    workers share one platform per pool (see ``_shares_platform_across_workers``).
    """
    manager = config.stash[_services_pool_manager_key]
    manager.register_collected_items(items)
    for item in items:
        module = item.getparent(pytest.Module)
        if module is None:
            continue
        if _POOL_FIXTURES & set(getattr(item, "fixturenames", ())):
            group = f"e2e-pool-{manager.config_hash_for_module(module.nodeid)}"
        else:
            group = module.nodeid
        item.add_marker(pytest.mark.xdist_group(name=group))


def append_services_pool_report_sections(
    item: pytest.Item,
    report: TestReport,
    *,
    metadata_section_name: str,
) -> None:
    """Append service-pool metadata and log tails to failed test reports."""
    if not report.failed:
        return

    metadata: dict[str, str] | None = None
    module = item.getparent(pytest.Module)
    if module is not None:
        manager = item.config.stash[_services_pool_manager_key]
        active_metadata = manager.describe_active_module_binding(module.nodeid)
        if active_metadata:
            metadata = {key: str(value) for key, value in active_metadata.items() if value is not None}

    log_path: Path | None = None
    if metadata and metadata.get("service_log_path"):
        log_path = Path(metadata["service_log_path"])
    if log_path is None and module is not None:
        log_paths_by_module = item.session.stash.get(_services_log_key, None)
        if isinstance(log_paths_by_module, dict):
            log_path = log_paths_by_module.get(module.nodeid)
    if log_path and log_path.exists():
        tail = _read_services_log_tail(log_path)
        if tail:
            header = f"--- services log (last {len(tail)} lines) [{log_path}] ---"
            report.sections.append(("Services Log", f"{header}\n{''.join(tail)}"))
    if metadata:
        report.sections.append(
            (
                metadata_section_name,
                "\n".join(f"{key}: {value}" for key, value in sorted(metadata.items())),
            )
        )


@pytest.fixture(scope="session")
def _services_pool_manager(
    request: pytest.FixtureRequest,
    tmp_path_factory: pytest.TempPathFactory,
) -> Iterator[E2EServicesPool]:
    manager = request.config.stash[_services_pool_manager_key]
    manager.bind_tmp_path_factory(tmp_path_factory)
    yield manager
    manager.shutdown_all()


@pytest.fixture(scope="module")
def _services_instance(
    request: pytest.FixtureRequest,
    _services_pool_manager: E2EServicesPool,
) -> Iterator[RunningServices]:
    module = request.node.getparent(pytest.Module)
    if module is None:
        raise RuntimeError("Expected module-scoped service-pool fixture to have a pytest module parent")
    services = _services_pool_manager.acquire_for_module(module)
    if services.log_path is not None:
        log_paths_by_module = request.session.stash.get(_services_log_key, None)
        if not isinstance(log_paths_by_module, dict):
            log_paths_by_module = {}
            request.session.stash[_services_log_key] = log_paths_by_module
        log_paths_by_module[module.nodeid] = services.log_path
    try:
        yield services
    finally:
        _services_pool_manager.release_for_module(module)


@pytest.fixture(scope="module")
def _services(_services_instance: RunningServices) -> Iterator[str]:
    yield _services_instance.url


def _services_pool_auth() -> TokenProvider | None:
    """Resolve bearer auth for the platform instance leased from ``E2EServicesPool``.

    Reads the same ``NHX_ACCESS_TOKEN`` / ``NHX_CONTEXT_NAME`` env the CLI honors.
    """
    access_token = os.environ.get("NHX_ACCESS_TOKEN")
    if access_token:
        return StaticToken(access_token)
    context_name = os.environ.get("NHX_CONTEXT_NAME")
    if context_name:
        return NemoClient.from_config(context=context_name)._auth
    return None


@pytest.fixture(scope="module", name="services_pool_client")
def services_pool_client(_services: str, _services_instance: RunningServices) -> Iterator[NemoClient]:
    """Typed platform client for the platform instance this module leased from ``E2EServicesPool``.

    The transport carries the base URL, admin headers and bearer auth itself so
    tests can also issue raw ``client._client.get("/path")`` requests against
    routes that have no typed endpoint.
    """
    headers = admin_headers() if _services_instance.auth_enabled else None
    auth = _services_pool_auth()
    http_client = httpx.Client(
        base_url=_services,
        headers=headers,
        auth=TokenProviderAuth(auth) if auth is not None else None,
        timeout=DEFAULT_TIMEOUT,
        **httpx_tls_config_from_env(),  # NHX_CLIENT_SSL_CERT_FILE: a cluster gateway with its own CA
    )
    client = NemoClient(
        base_url=_services,
        auth=auth,
        default_headers=headers,
        http_client=http_client,
        owns_http_client=True,
        retry=RetryPolicy(
            max_retries=2,
            retryable_status_codes=(408, 409, 429),
            retry_all_server_errors=True,
            respect_retry_decision_headers=True,
            respect_retry_after_headers=True,
        ),
    )
    try:
        yield client
    finally:
        client.close()


def client_as_principal(client: NemoClient, headers: Mapping[str, str]) -> NemoClient:
    """Return a fresh client for *client*'s platform that carries only *headers* as its identity.

    The pooled client's transport sends the admin principal headers on every
    request, so acting as another principal needs a new transport rather than a
    ``with_headers`` clone, which would merge the two identities.
    """
    auth = _services_pool_auth()
    return NemoClient(
        base_url=client.base_url,
        workspace=client.workspace,
        auth=auth,
        default_headers=dict(headers),
        http_client=httpx.Client(
            base_url=client.base_url,
            headers=dict(headers),
            auth=TokenProviderAuth(auth) if auth is not None else None,
            timeout=DEFAULT_TIMEOUT,
            **httpx_tls_config_from_env(),
        ),
        owns_http_client=True,
    )
