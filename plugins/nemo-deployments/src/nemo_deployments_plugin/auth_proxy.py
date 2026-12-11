# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Auth-proxy sidecar compilation.

Every deployment with platform auth enabled gets a loopback auth-proxy
sidecar injected: the nhx-api image running ``nemo services run --sidecars
auth-proxy``, which stamps ``X-NHX-Principal-Id: service:<identity>`` on the
workload's platform calls. The workload targets the proxy on localhost.

Injection is a no-op when platform auth is disabled — the workload's calls are
already trusted on the internal network, so no identity header is needed.
"""

from __future__ import annotations

from urllib.parse import urlsplit

from nemo_deployments_plugin.config import DeploymentsConfig
from nemo_deployments_plugin.entities import (
    Container,
    DeploymentConfig,
    EnvVar,
    ExecAction,
    Probe,
    RestartPolicy,
)
from nemo_helix_plugin.auth import AuthContext, platform_auth_enabled
from nemo_helix_plugin.auth.workload_identity import is_workload_identity_token_exchange_enabled
from nemo_helix_plugin.community_plugins.callback_identity import (
    PLUGIN_PRINCIPAL_PREFIX,
    PLUGIN_WORKLOAD_KIND,
    REGISTRY_PRINCIPAL,
    api_callback_principal,
    canonical_installation_id,
)
from nemo_helix_plugin.config import LOOPBACK_ADDRESSES, get_nemo_config
from nemo_helix_plugin.jobs.image import get_qualified_image

AUTH_PROXY_CONTAINER_NAME = "auth-proxy"
_NATIVE_SIDECAR_RESTART_POLICY: RestartPolicy = "Always"
_AUTH_PROXY_PRINCIPAL_ENVVAR = "NHX_AUTH_PROXY_PRINCIPAL"
_AUTH_PROXY_ON_BEHALF_OF_ENVVAR = "NHX_AUTH_PROXY_ON_BEHALF_OF"
_AUTH_PROXY_AUTH_CONTEXT_ENVVAR = "NHX_AUTH_PROXY_AUTH_CONTEXT"
_AUTH_PROXY_HOST_ENVVAR = "NHX_AUTH_PROXY_HOST"
_AUTH_PROXY_PORT_ENVVAR = "NHX_AUTH_PROXY_PORT"
_AUTH_PROXY_STATE_HOME_ENVVAR = "XDG_STATE_HOME"
_AUTH_PROXY_DATA_DIR_ENVVAR = "NHX_DATA_DIR"
_AUTH_PROXY_COMMAND = ["nemo", "services", "run", "--sidecars", "auth-proxy"]
_WORKLOAD_TLS_ENVVARS = frozenset({"NHX_CLIENT_SSL_CERT_FILE", "SSL_CERT_FILE"})


def auth_proxy_port() -> int:
    """Return the loopback port the auth-proxy sidecar listens on."""
    return get_nemo_config(DeploymentsConfig).auth_proxy_port


def _upstream_base_url(*, docker: bool, advertised: bool = False) -> str:
    """Return the platform base URL the sidecar forwards to, reachable from its container.

    In docker mode the platform base URL is often a host loopback the container
    cannot reach; substitute the docker-reachable host (e.g. host.docker.internal)
    the same way jobs do. In k8s the base URL is the in-cluster Service DNS and is
    used verbatim.
    """
    from nemo_helix_plugin.config import determine_loopback_override, get_platform_config

    platform = get_platform_config()
    base_url = (platform.effective_advertised_base_url if advertised else platform.base_url).rstrip("/")
    if not docker:
        return base_url
    override = determine_loopback_override()
    if not override:
        return base_url
    parts = urlsplit(base_url)
    if (parts.hostname or "").lower() not in LOOPBACK_ADDRESSES:
        return base_url
    netloc = override if parts.port is None else f"{override}:{parts.port}"
    return parts._replace(netloc=netloc).geturl()


def build_auth_proxy_container(
    config: DeploymentConfig, *, docker: bool = False, auth_context: AuthContext | None = None
) -> Container | None:
    """Return the auth-proxy sidecar Container for *config*, or None.

    Returns None when platform auth is disabled. Every authenticated managed
    deployment gets a proxy, regardless of persisted opt-in flags.
    Pass ``docker=True`` so the sidecar's upstream is rewritten to a
    docker-reachable host.

    Delegation claims come only from *auth_context*, captured on the Deployment
    at creation. Do not populate it from the caller's DeploymentConfig fields.
    """
    if not platform_auth_enabled():
        return None

    deployments_config = get_nemo_config(DeploymentsConfig)
    identity = config.auth_proxy_sidecar_identity or "deployments"
    if auth_context is None:
        raise ValueError("auth-proxy delegation requires captured creator auth context")
    on_behalf_of = auth_context.principal_on_behalf_of or auth_context.principal_id
    if not on_behalf_of:
        raise ValueError("auth-proxy delegation requires a captured creator identity")
    if config.auth_proxy_sidecar_on_behalf_of and config.auth_proxy_sidecar_on_behalf_of != on_behalf_of:
        raise ValueError("auth-proxy on-behalf-of identity does not match its captured creator")
    spec = config.workload_identity
    plugin_workload = (spec is not None and spec.workload_kind == PLUGIN_WORKLOAD_KIND) or REGISTRY_PRINCIPAL in (
        auth_context.principal_id,
        auth_context.principal_on_behalf_of,
    )
    if plugin_workload:
        principal = api_callback_principal(f"{config.workspace}/{config.name}")
        if (
            not docker
            or not is_workload_identity_token_exchange_enabled()
            or not spec
            or not spec.enabled
            or spec.workload_kind != PLUGIN_WORKLOAD_KIND
            or canonical_installation_id(spec.workload_id) is None
            or principal is None
            or auth_context.principal_id != REGISTRY_PRINCIPAL
            or auth_context.principal_on_behalf_of
        ):
            raise ValueError("Plugin callback sidecar requires registry-owned Docker workload token exchange")
        identity = principal.removeprefix("service:")
    elif f"service:{identity}".startswith(PLUGIN_PRINCIPAL_PREFIX):
        raise ValueError("Plugin service identities are reserved for registry-owned deployments")
    port = deployments_config.auth_proxy_port
    image = deployments_config.auth_proxy_image or get_qualified_image(deployments_config.auth_proxy_image_name)

    upstream = _upstream_base_url(docker=docker, advertised=plugin_workload)
    if plugin_workload and urlsplit(upstream).scheme != "https":
        raise ValueError("Plugin callback sidecar requires a Docker-reachable HTTPS platform endpoint")
    env = [
        EnvVar(name="NHX_BASE_URL", value=upstream),
        EnvVar(name=_AUTH_PROXY_PRINCIPAL_ENVVAR, value=identity),
        EnvVar(name=_AUTH_PROXY_HOST_ENVVAR, value="127.0.0.1"),
        EnvVar(name=_AUTH_PROXY_PORT_ENVVAR, value=str(port)),
        # OpenShift runs workloads with an arbitrary UID that cannot write the
        # image-owned /home/nvs directory. ``nemo services run`` persists its
        # process lock and descriptor under XDG_STATE_HOME, so keep that
        # ephemeral state in the universally writable container /tmp instead.
        EnvVar(name=_AUTH_PROXY_STATE_HOME_ENVVAR, value="/tmp"),
        # Same reason: keep the default data dir off the image-owned home.
        EnvVar(name=_AUTH_PROXY_DATA_DIR_ENVVAR, value="/tmp/nhx-data"),
    ]
    if not plugin_workload:
        env.append(EnvVar(name=_AUTH_PROXY_ON_BEHALF_OF_ENVVAR, value=on_behalf_of))
        env.append(EnvVar(name=_AUTH_PROXY_AUTH_CONTEXT_ENVVAR, value=auth_context.model_dump_json()))

    # Token exchange uses the same gateway and mounted CA files as the primary
    # workload. Copy only its CA paths, never its credentials or identity knobs.
    # Trusted-header delegation uses platform trust rather than workload input.
    # Plugin env is publisher-authored. Its CA overrides are not the proxy's trust roots.
    if (
        not plugin_workload
        and config.workload_identity is not None
        and config.workload_identity.enabled
        and config.containers
    ):
        env.extend(
            item.model_copy()
            for item in config.containers[0].env
            if item.name in _WORKLOAD_TLS_ENVVARS and item.value is not None
        )

    return Container(
        name=AUTH_PROXY_CONTAINER_NAME,
        image=image,
        command=list(_AUTH_PROXY_COMMAND),
        env=env,
    ).model_copy(
        update={
            "restart_policy": _NATIVE_SIDECAR_RESTART_POLICY,
            # The proxy binds loopback only, so a pod-IP httpGet probe would be
            # refused; exec-probe curls localhost inside the container netns.
            "readiness_probe": Probe(
                exec=ExecAction(command=["sh", "-c", f"curl -sf http://127.0.0.1:{port}/healthz"]),
                initialDelaySeconds=1,
                periodSeconds=5,
                failureThreshold=12,
            ),
        }
    )


def is_auth_proxy_container(container: Container) -> bool:
    """Return whether a compiled container is the platform auth-proxy sidecar."""
    env_names = {env.name for env in container.env}
    return (
        container.name == AUTH_PROXY_CONTAINER_NAME
        and container.command == _AUTH_PROXY_COMMAND
        and _AUTH_PROXY_PRINCIPAL_ENVVAR in env_names
    )
