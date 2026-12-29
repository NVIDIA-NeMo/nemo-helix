# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Models for provisioning the job-level Gym sandbox host.

Defines the create/spec and config shapes used by ``SandboxedGymHostProvider`` and
``SandboxedGymActor``. Episode egress policy construction lives in
:mod:`sandboxed_gym.egress`.
"""

import json
import os
from dataclasses import dataclass, field
from http.client import HTTPResponse
from typing import Any, Generic, Literal, Mapping, TypeVar
from urllib.request import HTTPRedirectHandler, Request, build_opener

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from sandboxed_gym.config import K8S_LABEL_VALUE_RE
from sandboxed_gym.egress import EgressAllowlist
from sandboxed_gym.wire import BROKER_TOKEN_ENV, BROKER_URL_ENV

#: The Gym commit the Gym host and tasks images install (``docker/locks/nhx-gym-{host,tasks}/pyproject.toml``).
#: Evals requires a host to report it, so an older ``sandbox_runtime_image`` cannot skip the rollout contract.
PINNED_GYM_REVISION = "b4c8b03daf3f531ee0e43ab6bcbbd0306c013e25"

DEFAULT_JOB_ID = "nemo-rl-job"
DEFAULT_RUNTIME_HTTP_PORT = 8080
DEFAULT_MAX_ROLLOUT_BYTES = 268_435_456  # 256 MiB
DEFAULT_HOST_TTL_S = 14_400  # 4 hours
DEFAULT_HOST_READY_TIMEOUT_S = 15 * 60
DEFAULT_ROLLOUT_TIMEOUT_S = 30 * 60
# A batch is split into bounded POSTs so request duration and response size track the chunk rather
# than the batch. Tune the two together: concurrency offsets the split.
#: A request that failed faster than this cannot have been cut for staying open too long.
MIN_PROXY_CUTOFF_S = 30.0
DEFAULT_ROLLOUT_CHUNK_SIZE = 8
DEFAULT_ROLLOUT_MAX_IN_FLIGHT = 8
# Applied to transport failures only. An error the host itself reported is deterministic, so
# retrying it just spends generation time to fail the same way.
DEFAULT_ROLLOUT_MAX_ATTEMPTS = 3
DEFAULT_ROLLOUT_RETRY_BACKOFF_S = 5.0

FORBIDDEN_BOOTSTRAP_ENV_PREFIXES = ("OPENSANDBOX_", "OPEN_SANDBOX_")
FORBIDDEN_BOOTSTRAP_ENV_KEYS = frozenset(
    {
        "OPENSANDBOX_API_KEY",
        "RAY_ADDRESS",
        "ray_head_node_address",
        "RAY_HEAD_NODE_ADDRESS",
    }
)

TProvider = TypeVar("TProvider")


class GymHostVolumeMount(BaseModel):
    """PVC mount into the job sandbox."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    pvc_claim: str = Field(min_length=1)
    sub_path: str = ""
    mount_path: str = Field(min_length=1)
    read_only: bool = False

    @field_validator("mount_path")
    @classmethod
    def _absolute_mount_path(cls, value: str) -> str:
        if not value.startswith("/"):
            raise ValueError(f"mount_path must be absolute, got {value!r}")
        return value


class GymHostEgressRule(BaseModel):
    """Allowed egress destination (FQDN, Service DNS, or IP) plus port.

    ``host`` is the OpenSandbox egress sidecar target (hostname or IP). ``port``
    is recorded for platform NetworkPolicy emission; the sidecar match is
    address/hostname-only. Prefer Service DNS / FQDN for model endpoints; the
    episode broker may advertise a node IP when no Service DNS exists.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    host: str = Field(min_length=1)
    port: int = Field(ge=1, le=65535)

    @field_validator("host")
    @classmethod
    def _nonempty_host(cls, value: str) -> str:
        host = value.strip().rstrip(".")
        if not host:
            raise ValueError("egress host cannot be blank")
        return host


class GymHostSpec(BaseModel):
    """Create parameters for one job-level Gym host sandbox."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    job_id: str = Field(min_length=1)
    runtime_image: str = Field(min_length=1)
    environment_mount: GymHostVolumeMount
    dataset_mount: GymHostVolumeMount | None = None
    workspace_mount: GymHostVolumeMount
    egress_allow: tuple[GymHostEgressRule, ...] = ()
    bootstrap_env: Mapping[str, str] = Field(default_factory=dict)
    labels: Mapping[str, str] = Field(default_factory=dict)
    max_request_bytes: int = Field(default=DEFAULT_MAX_ROLLOUT_BYTES, gt=0)
    max_response_bytes: int = Field(default=DEFAULT_MAX_ROLLOUT_BYTES, gt=0)
    ttl_s: int | None = DEFAULT_HOST_TTL_S
    # How long OpenSandbox may wait for the pod to become Running (image pull).
    ready_timeout_s: float | None = Field(default=float(DEFAULT_HOST_READY_TIMEOUT_S), gt=0)
    resources: Mapping[str, str] | None = None
    runtime_http_port: int = Field(default=DEFAULT_RUNTIME_HTTP_PORT, ge=1, le=65535)
    # Every policy is deny-by-default. This switch explicitly adds the public DNS-suffix
    # whitelist -- never a public CIDR, so reaching public space still requires resolving an
    # allowed name through the sidecar's proxy.
    allow_internet: bool = False
    public_dns_allow: tuple[str, ...] | None = None
    # Nameservers to keep out of the deny ranges. Defaults to the trusted process's own.
    resolver_addresses: tuple[str, ...] | None = None
    entrypoint: tuple[str, ...] | None = None
    # The protocol the orchestrator will use to send rollouts. A provider whose connection to the host can drop
    # mid-request, such as one reached through port connections, refuses ``sync``: a drop there loses the batch.
    rollout_protocol: Literal["sync", "async"] = "sync"

    @field_validator("job_id")
    @classmethod
    def _check_job_id(cls, value: str) -> str:
        if not K8S_LABEL_VALUE_RE.match(value):
            raise ValueError(f"job_id must be a valid Kubernetes label value: {value!r}")
        return value

    @field_validator("bootstrap_env")
    @classmethod
    def _reject_forbidden_bootstrap(cls, value: Mapping[str, str]) -> Mapping[str, str]:
        validate_bootstrap_env(value)
        return dict(value)

    @model_validator(mode="after")
    def _check_mount_roles(self) -> "GymHostSpec":
        if not self.environment_mount.read_only:
            raise ValueError("environment_mount must be read-only")
        if self.dataset_mount is not None and not self.dataset_mount.read_only:
            raise ValueError("dataset_mount must be read-only when present")
        if self.workspace_mount.read_only:
            raise ValueError("workspace_mount must be read-write")
        return self

    @property
    def egress_allowlist(self) -> EgressAllowlist:
        """This tier's egress inputs, in the shape both sandbox tiers share.

        ``GymHostEgressRule.port`` is dropped: the sidecar matches on address or hostname only,
        and the port is carried for platform NetworkPolicy emission instead.
        """
        return EgressAllowlist(
            targets=tuple(rule.host for rule in self.egress_allow),
            allow_internet=self.allow_internet,
            public_dns_allow=self.public_dns_allow or (),
            resolver_addresses=self.resolver_addresses,
        )


@dataclass(frozen=True)
class GymHostHandle(Generic[TProvider]):
    """Handle returned after a job host is created.

    ``provider`` is the provider instance that owns the host. Its internal
    resource handle remains private to the adapter.
    """

    host_id: str
    health_url: str
    rollout_url: str
    #: Headers the host's address needs, which may be handed on: the session descriptor carries them
    #: to sandboxed job code and to other jobs.
    headers: Mapping[str, str] = field(default_factory=dict)
    provider: TProvider | None = None
    #: The most a request and its response can spend getting to and from the host, which :func:`open_host` adds
    #: to every timeout. Nonzero when the host can't stream its heartbeats back, such as through the sandbox
    #: mailbox: then the caller's timeout must outlast the host's own deadline, or a batch the host gives up on
    #: reaches the caller as a socket timeout instead of the host's ``deadline_exceeded``.
    transit_s: float = 0.0
    #: Credentials for this process's own requests to the host, such as OpenSandbox's API key, which a
    #: server with tenants requires on proxied requests and which can reach every sandbox of the tenant.
    #: Private, and read only by :func:`open_host`: they never go into the session descriptor, and
    #: never onto a request that follows a redirect.
    _credentials: Mapping[str, str] = field(default_factory=dict, repr=False)


class _RefuseRedirects(HTTPRedirectHandler):
    """Make a redirect an ``HTTPError`` with its 3xx status instead of a new request."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: D102
        return None


def open_host(
    host: GymHostHandle,
    url: str,
    *,
    timeout: float,
    method: str = "GET",
    data: bytes | None = None,
    headers: Mapping[str, str] | None = None,
) -> HTTPResponse:
    """Send a request to the Gym host with its address headers and credentials, refusing redirects.

    The only way the host's credentials go on a request. urllib copies every header onto a
    redirected request, wherever it points, and the host runs untrusted code whose responses come back
    through the proxy: following its redirect would send our credentials, and this trusted process's
    request, wherever it chose. A redirect raises ``HTTPError`` with its 3xx status instead, which
    callers already handle like any other refused request.

    ``timeout`` is extended by the host's ``transit_s``.
    """
    request = Request(url, data=data, method=method, headers={**(headers or {}), **host.headers, **host._credentials})
    return build_opener(_RefuseRedirects).open(request, timeout=timeout + host.transit_s)


class SandboxNetworkPolicy(BaseModel):
    """Allow-only egress settings under ``env.nemo_gym.sandbox.network_policy``."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    egress_allow: list[GymHostEgressRule] = Field(default_factory=list)
    # Additional suffixes consulted only when ``allow_internet`` is true.
    public_dns_allow: tuple[str, ...] | None = None
    # Set when the sandbox resolves through a different nameserver than the trusted process.
    resolver_addresses: tuple[str, ...] | None = None


class SandboxConfig(BaseModel):
    """Job sandbox settings under ``env.nemo_gym.sandbox``."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    image: str = Field(min_length=1)
    env_mount_path: str = "/job/environment"
    dataset_mount_path: str = "/job/dataset"
    work_mount_path: str = "/job/work"
    max_request_bytes: int = Field(default=DEFAULT_MAX_ROLLOUT_BYTES, gt=0)
    max_response_bytes: int = Field(default=DEFAULT_MAX_ROLLOUT_BYTES, gt=0)
    ttl_s: int = Field(default=DEFAULT_HOST_TTL_S, gt=0)
    network_policy: SandboxNetworkPolicy
    resources: dict[str, str] | None = None
    allow_internet: bool = False
    environment_pvc_claim: str = Field(min_length=1)
    environment_sub_path: str = ""
    dataset_pvc_claim: str | None = None
    dataset_sub_path: str = ""
    workspace_pvc_claim: str = Field(min_length=1)
    workspace_sub_path: str = ""
    runtime_http_port: int = Field(default=DEFAULT_RUNTIME_HTTP_PORT, ge=1, le=65535)
    ready_timeout_s: float = Field(default=float(DEFAULT_HOST_READY_TIMEOUT_S), gt=0)
    # Gym's /health wait once the sandbox runs; unset reuses ready_timeout_s, which also covers the pull.
    bootstrap_timeout_s: float | None = Field(default=None, gt=0)
    rollout_timeout_s: float = Field(default=float(DEFAULT_ROLLOUT_TIMEOUT_S), gt=0)
    rollout_chunk_size: int = Field(default=DEFAULT_ROLLOUT_CHUNK_SIZE, gt=0)
    rollout_max_in_flight: int = Field(default=DEFAULT_ROLLOUT_MAX_IN_FLIGHT, gt=0)
    rollout_max_attempts: int = Field(default=DEFAULT_ROLLOUT_MAX_ATTEMPTS, ge=1)
    rollout_admission_window_s: float | None = Field(
        default=None,
        gt=0,
        description=(
            "Seconds from the start of a batch during which new rollouts may be sent. Rollouts already running "
            "when it ends continue, and those never sent are returned as skipped. Setting it also keeps completed "
            "results when a reply is lost, and reuses a slot only once its reply shows the slot is free. Requires "
            "rollout_chunk_size=1 and rollout_max_attempts=1. Unset, rollouts have no start cutoff and one failed "
            "chunk fails the batch."
        ),
    )
    rollout_retry_backoff_s: float = Field(default=DEFAULT_ROLLOUT_RETRY_BACKOFF_S, ge=0)
    # How a chunk reaches the host. "sync" holds one request open per chunk until its results return.
    # "async" submits the chunk under a request id and asks for its results in short requests, so a dropped
    # connection costs a retry instead of the batch; it needs a host image that advertises async_rollouts_v1.
    rollout_protocol: Literal["sync", "async"] = "sync"
    # How long one async results request waits on the host for a chunk to finish.
    rollout_results_wait_s: float = Field(default=30.0, gt=0, le=60)
    host_provider_options: dict[str, Any] = Field(default_factory=dict)
    entrypoint: list[str] | None = None
    # Operator settings for a Gym host image with a container engine: the size of its storage file in bytes
    # (unset keeps the image's default), and whether to mount it with discard.
    container_storage_bytes: int | None = Field(default=None, gt=0)
    container_storage_discard: bool = False

    @model_validator(mode="after")
    def _async_in_flight_fits_the_host(self) -> "SandboxConfig":
        # The host keeps every async batch until its result is acknowledged and refuses more than its limit,
        # so a job with more chunks in flight would spend its retries on refusals instead of failing up front.
        if self.rollout_protocol != "async":
            return self
        # Imported here: the host module is large, and only the async protocol needs its limit.
        from sandboxed_gym.runtime.gym_host_runtime import DEFAULT_MAX_PENDING_ROLLOUTS

        if self.rollout_max_in_flight > DEFAULT_MAX_PENDING_ROLLOUTS:
            raise ValueError(
                f"rollout_max_in_flight ({self.rollout_max_in_flight}) is above the {DEFAULT_MAX_PENDING_ROLLOUTS} "
                f"batches the Gym host keeps for rollout_protocol async"
            )
        return self


class NemoGymSandboxedConfig(BaseModel):
    """Sandboxed-mode fields under ``env.nemo_gym``."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    sandboxed: bool = False
    host_provider: str = "opensandbox"
    environment_path: str | None = None
    environment_offline: bool = False
    reuse_image_gym_install: bool = False
    sandbox: SandboxConfig | None = None
    job_id: str = DEFAULT_JOB_ID
    episode_broker: dict[str, Any] = Field(default_factory=dict)

    @field_validator("job_id", mode="before")
    @classmethod
    def _default_job_id(cls, value: str | None) -> str | None:
        # The platform compiler may emit an explicit null or an empty string rather than omitting
        # the key. All three mean "unset", and the default belongs here rather than at each
        # reader's call site. Anything else is passed through for the field's own validation.
        if value is None or value == "":
            return DEFAULT_JOB_ID
        return value

    @model_validator(mode="after")
    def _require_sandbox_when_enabled(self) -> "NemoGymSandboxedConfig":
        if self.sandboxed and self.sandbox is None:
            raise ValueError("env.nemo_gym.sandboxed=true requires env.nemo_gym.sandbox to be set")
        return self


def validate_bootstrap_env(env: Mapping[str, str]) -> None:
    """Raise if ``env`` contains OpenSandbox credentials or training Ray addresses."""
    for key in env:
        if key in FORBIDDEN_BOOTSTRAP_ENV_KEYS:
            raise ValueError(
                f"bootstrap_env must not contain {key!r}; OpenSandbox credentials and "
                "training Ray addresses stay in the trusted actor"
            )
        for prefix in FORBIDDEN_BOOTSTRAP_ENV_PREFIXES:
            if key.startswith(prefix):
                raise ValueError(f"bootstrap_env must not contain OpenSandbox credential key {key!r}")


def uv_env_passthrough() -> dict[str, str]:
    """Env the in-sandbox Gym host needs to find the image-baked uv cache / venv dirs.

    Forwarded rather than assumed: the sandbox image is configurable, so it may not set
    these itself. None is a credential, so all are safe to cross the boundary.
    """
    return {
        key: os.environ[key] for key in ("NRL_CONTAINER", "UV_CACHE_DIR", "NEMO_GYM_VENV_DIR") if os.environ.get(key)
    }


def build_bootstrap_env(
    job_id: str,
    environment_path: str,
    work_path: str,
    broker_url: str,
    broker_token: str,
    max_request_bytes: int,
    max_response_bytes: int,
    dataset_path: str | None = None,
    rollout_deadline_s: float | None = None,
    extra: Mapping[str, str] | None = None,
) -> dict[str, str]:
    """Build the bootstrap environment injected into the job sandbox.

    Publishes the broker under both ``NHX_BROKER_*`` and Gym's ``BROKER_*_ENV`` names so the
    runtime and ``Sandbox`` agree on the endpoint.
    """
    env: dict[str, str] = {
        "NHX_JOB_ID": job_id,
        "NHX_ENVIRONMENT_PATH": environment_path,
        "NHX_WORK_PATH": work_path,
        "NHX_BROKER_URL": broker_url,
        "NHX_BROKER_TOKEN": broker_token,
        BROKER_URL_ENV: broker_url,
        BROKER_TOKEN_ENV: broker_token,
        "NHX_MAX_REQUEST_BYTES": str(max_request_bytes),
        "NHX_MAX_RESPONSE_BYTES": str(max_response_bytes),
    }
    if rollout_deadline_s is not None:
        # The host gives up just before the client would, so a stuck batch comes back as a
        # readable error instead of the client's own socket timeout.
        env["NHX_ROLLOUT_DEADLINE_S"] = str(rollout_deadline_s)
    if dataset_path is not None:
        env["NHX_DATASET_PATH"] = dataset_path
    if extra:
        # `extra` carries caller-supplied variables, and a caller does not get to move the broker
        # endpoint or the mount paths: pointing NHX_BROKER_URL at its own listener would take the
        # host's rollouts outside the sandbox's mediation entirely.
        reserved = sorted(set(extra) & set(env))
        if reserved:
            raise ValueError(
                f"bootstrap_env additions must not redefine {', '.join(reserved)}; "
                "these name the broker endpoint and the sandbox's mounts."
            )
        env.update(dict(extra))
    validate_bootstrap_env(env)
    return env


class GymHostBootstrapFailed(RuntimeError):
    """The host started its HTTP server but never finished bootstrapping."""


def render_host_error(error: object) -> str:
    """Render a host error envelope, ending with the host's own output when it sent any."""
    if not isinstance(error, Mapping):
        return str(error) if error is not None else "no detail reported"

    tail = error.get("host_output_tail")
    summary = {key: value for key, value in error.items() if key != "host_output_tail"}
    rendered = json.dumps(summary)[:2000]
    if isinstance(tail, list) and tail:
        # Every line the host sent. It already bounded the tail against its own response budget, and
        # re-bounding here would drop diagnostics that survived the wire.
        lines = "\n".join(str(line) for line in tail)
        rendered = f"{rendered}\n--- gym host output ({len(tail)} lines) ---\n{lines}"
    return rendered
