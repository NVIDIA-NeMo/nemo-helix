# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Broker + Gym host lifecycle (Ray-free). Returns raw Gym host results."""

from __future__ import annotations

import asyncio
import contextvars
import functools
import http.client
import json
import logging
import os
import signal
import threading
import time
import urllib.error
import uuid
from atexit import register as register_atexit
from collections.abc import Awaitable, Callable, Coroutine, Mapping
from concurrent.futures import Future
from os import kill
from signal import signal as set_signal_handler
from types import FrameType
from typing import Any, Protocol, TypeVar
from urllib.parse import urlparse, urlunsplit

import sandboxed_gym.job_reaper as job_reaper
from sandboxed_gym.broker import EpisodeBrokerServer
from sandboxed_gym.config import BrokerEndpoint
from sandboxed_gym.host.models import (
    MIN_PROXY_CUTOFF_S,
    GymHostEgressRule,
    GymHostHandle,
    GymHostSpec,
    GymHostVolumeMount,
    build_bootstrap_env,
    open_host,
    render_host_error,
)
from sandboxed_gym.host.provider import SandboxedGymHostProvider, get_host_provider
from sandboxed_gym.model_routes import ModelRoutes
from sandboxed_gym.rollout_events import RolloutOutcome, failed_rollout_ended, rollout_outcome
from sandboxed_gym.run_sync import run_coro_sync
from sandboxed_gym.runtime.agent_bundle import AGENT_EXECUTABLE_ENV_KEY
from sandboxed_gym.runtime.container_engine import STORAGE_DISCARD_ENV, STORAGE_SIZE_ENV
from sandboxed_gym.runtime.gym_host_runtime import (
    ENVIRONMENT_OFFLINE_ENV_KEY,
    ENVIRONMENT_PACKAGE_REQUIRED_ENV_KEY,
    GYM_GLOBAL_CONFIG_ENV_KEY,
    HOST_OVERRIDES_ENV_KEY,
    JOB_ENV_ENV_KEY,
    REUSE_IMAGE_GYM_INSTALL_ENV_KEY,
    UV_OFFLINE_ENV_KEY,
    encode_job_env,
)
from sandboxed_gym.runtime.rollout_evidence import InvalidRolloutEvidence
from sandboxed_gym.serve_config import (
    SandboxedGymServeConfig,
    SandboxedGymSessionDescriptor,
)

LOGGER = logging.getLogger(__name__)

#: Signals a container runtime sends before SIGKILL. SIGKILL and node loss cannot be caught and
#: stay the sandbox ttl_s's problem.
TERMINATION_SIGNALS = (signal.SIGTERM, signal.SIGINT)

# Registered shutdown hooks for this process.
_TERMINATION_SHUTDOWNS: list[Callable[[], object]] = []

#: Job ids this process has already armed. A second call must not replace the
#: signal handler the first one installed.
_INSTALLED: set[str] = set()

T = TypeVar("T")

# How long past the host's own rollout deadline a bounded rollout may take to come back. The host normally
# answers at its deadline, so running past this means it stopped answering.
_LOST_REPLY_GRACE_S = 60.0
# The most time spent releasing a batch whose submit answer was lost. It follows the grace period above.
_RELEASE_TIMEOUT_S = 30.0


def _run_in_daemon_thread(call: Callable[[], T]) -> asyncio.Future[T]:
    """Run ``call`` in its own thread, which the process does not wait for at exit, unlike an executor's.

    A caller that gives up on a blocked request cannot stop its thread.
    """
    future: Future[T] = Future()

    def run() -> None:
        try:
            result = call()
        except BaseException as exc:  # noqa: BLE001
            future.set_exception(exc)
        else:
            future.set_result(result)

    future.set_running_or_notify_cancel()
    threading.Thread(target=run, name="gym-rollout", daemon=True).start()
    return asyncio.wrap_future(future)


class RolloutTransportError(RuntimeError):
    """A failed rollout POST, tagged with where it failed and whether a retry can help."""

    def __init__(self, message: str, *, retryable: bool, origin: str, sent: bool = True) -> None:
        super().__init__(message)
        self.retryable = retryable
        #: False only when no connection was opened, so the host cannot be running the request.
        self.sent = sent
        #: "proxy" (in transit), "sandbox" (the host reported it), or "client" (our own limits).
        self.origin = origin


def _decode_json_object(body: str) -> Mapping[str, Any] | None:
    try:
        decoded = json.loads(body)
    except (ValueError, TypeError):
        return None
    return decoded if isinstance(decoded, Mapping) else None


def _sandbox_reported_error(body: str) -> str | None:
    """The Gym host's own error message from a response body, or None.

    The host wraps its failures as ``{"error": {"code", "message"}}``. The sandbox proxy uses a
    *flat* ``{"code", "message"}``, so looking only for this nested envelope is what keeps a proxy
    timeout from being reported as an environment failure.
    """
    decoded = _decode_json_object(body)
    if decoded is None or decoded.get("error") is None:
        return None
    return render_host_error(decoded["error"])


def _json_bytes(value: Any) -> bytes:
    """``value`` as a UTF-8 JSON request body."""
    return json.dumps(value).encode("utf-8")


def _error_body(exc: urllib.error.HTTPError) -> str | None:
    """An HTTP error's body, or None if the connection dropped while it was being read.

    Read inside an ``except HTTPError`` block, where a second exception would skip the caller's other handlers
    and escape as itself. None is kept apart from an empty body so a caller can tell a body that arrived empty
    from one that was lost: the body is what says whether the proxy or the host answered.
    """
    try:
        return exc.read().decode("utf-8", errors="replace")
    except (OSError, http.client.HTTPException):
        return None


def _async_http_error(url: str, exc: urllib.error.HTTPError, *, submit: bool) -> RolloutTransportError:
    """Classify an HTTP error from an async rollout route.

    Every async request is safe to resend, so anything that might pass is retryable; only what the host
    itself refused, or a host without the API, fails the chunk at once.
    """
    # A lost body changes nothing here: every request is resent under its id, so the status decides.
    detail = _error_body(exc) or ""
    if submit and exc.code == 404:
        return RolloutTransportError(
            f"the Gym host at {url} has no async rollout API (HTTP 404): its image predates it. Use a newer "
            f"host image, or set sandbox.rollout_protocol to sync",
            retryable=False,
            origin="sandbox",
        )
    reported = _sandbox_reported_error(detail)
    # 429: too many unacknowledged batches on the host, which clears as results are collected. A 503 the host
    # did not write comes from something in between; the host's own 503 is a failed bootstrap, which won't pass.
    if exc.code == 429 or (exc.code == 503 and reported is None):
        return RolloutTransportError(
            f"the Gym host at {url} is not taking rollouts yet (HTTP {exc.code}): {detail[:512]}",
            retryable=True,
            origin="sandbox" if exc.code == 429 else "proxy",
        )
    if reported is not None:
        # The host refused the request itself, so sending it again gets the same answer.
        return RolloutTransportError(
            f"the Gym host refused {url} (HTTP {exc.code}): {reported}", retryable=False, origin="sandbox"
        )
    return RolloutTransportError(
        f"{url} was rejected in transit with HTTP {exc.code}: {detail[:512]}", retryable=True, origin="proxy"
    )


def _proxy_reported_error(body: str) -> str | None:
    """The sandbox proxy's own error from a response body, or None.

    The proxy emits a flat ``{"code", "message"}`` with no nested ``error`` key, including when its
    read timeout fires -- where the underlying ``ReadTimeout`` stringifies to an empty message.
    That is a decision the proxy already made, not a dropped connection: retrying re-runs
    generation for the same wall time and fails the same way.
    """
    decoded = _decode_json_object(body)
    if decoded is None or "error" in decoded:
        return None
    code = decoded.get("code")
    message = decoded.get("message", "")
    if not isinstance(code, str) or not isinstance(message, str):
        return None
    return f"{code}: {message}".strip()


def _transit_failure_hint(elapsed: float) -> str:
    """Name the likely cause of a POST that failed in transit, from how long it ran."""
    if elapsed < MIN_PROXY_CUTOFF_S:
        return (
            "too fast to be the proxy's request-duration cap, so the host stopped answering -- "
            "check whether the sandbox is still running (OOMKilled, evicted, or crashed)"
        )
    return (
        "the sandbox proxy caps how long one request may stay open, so lower "
        "sandbox.rollout_chunk_size if this persists"
    )


class _SessionAsyncRunner:
    """Run all OpenSandbox SDK calls for one host on the same asyncio loop.

    The SDK's HTTP client is tied to the loop that created the sandbox. If we call
    ``asyncio.run()`` separately for create, wait-ready, and destroy, the first loop
    is already closed when we try to tear the sandbox down, and the pod is leaked.
    """

    def __init__(self) -> None:
        self._loop = asyncio.new_event_loop()
        self._ready = threading.Event()
        self._thread = threading.Thread(target=self._serve, name="sandboxed-gym-sdk", daemon=True)
        self._thread.start()
        # Wait until the loop is running before anyone calls run().
        self._ready.wait()

    def _serve(self) -> None:
        asyncio.set_event_loop(self._loop)
        self._ready.set()
        self._loop.run_forever()
        self._loop.close()

    def run(self, coro: Coroutine[Any, Any, T]) -> T:
        """Wait until this coroutine finishes on the shared loop."""
        return asyncio.run_coroutine_threadsafe(coro, self._loop).result()

    def close(self) -> None:
        """Stop the shared loop."""
        self._loop.call_soon_threadsafe(self._loop.stop)
        self._thread.join()


def apply_sandbox_runtime_defaults(global_config: dict[str, Any]) -> dict[str, Any]:
    """Inject sandbox-local infra defaults only (not RL training knobs)."""
    from sandboxed_gym.host.entrypoint import gym_uv_cache_dir, gym_uv_venv_dir
    from sandboxed_gym.netutil import (
        DEFAULT_BROKER_PORT_RANGE_HIGH,
        DEFAULT_BROKER_PORT_RANGE_LOW,
    )

    cfg = dict(global_config)
    cfg.pop("ray_head_node_address", None)
    cfg.pop("nemo_gym_log_dir", None)
    cfg.setdefault("default_host", "127.0.0.1")
    cfg.setdefault("port_range_low", DEFAULT_BROKER_PORT_RANGE_LOW)
    cfg.setdefault("port_range_high", DEFAULT_BROKER_PORT_RANGE_HIGH)
    cfg.setdefault("global_aiohttp_connector_limit_per_host", 16_384)
    cfg.setdefault("global_aiohttp_connector_limit", 65_536)
    cfg.setdefault("uv_cache_dir", gym_uv_cache_dir())
    cfg.setdefault("uv_venv_dir", gym_uv_venv_dir())
    # Makes Gym pass `--python <venv>/bin/python` rather than inferring a target: the training
    # image sets an absolute UV_PYTHON, which outranks the venv Gym just activated and sends the
    # install into a read-only interpreter tree. The only symptom is every Gym server dying with
    # "Process `policy_model` finished unexpectedly!".
    cfg.setdefault("uv_pip_set_python", True)
    # Use the venvs the host image prebuilt instead of re-running `uv pip install` into each one on
    # every start. That reinstall resolves against the package index, which a sandbox's egress policy
    # normally denies, so the component dies with "Process `mcqa` finished unexpectedly!". A
    # component with no prebuilt venv (a FileSet's own server) is still installed.
    cfg.setdefault("skip_venv_if_present", True)
    return cfg


def collect_gym_host_egress_allows(
    *,
    configured: list[GymHostEgressRule] | tuple[GymHostEgressRule, ...],
    broker_host: str,
    broker_port: int,
    base_urls: list[str] | tuple[str, ...],
    extra: tuple[GymHostEgressRule, ...] = (),
) -> tuple[GymHostEgressRule, ...]:
    rules = list(configured)
    rules.extend(extra)
    rules.append(GymHostEgressRule(host=broker_host, port=broker_port))
    for base_url in base_urls:
        if not base_url:
            continue
        parsed = urlparse(str(base_url))
        if not parsed.hostname:
            continue
        port = parsed.port or (443 if parsed.scheme == "https" else 80)
        rules.append(GymHostEgressRule(host=parsed.hostname, port=port))
    deduped: dict[tuple[str, int], GymHostEgressRule] = {}
    for rule in rules:
        deduped.setdefault((rule.host, rule.port), rule)
    return tuple(deduped.values())


#: Room left under Linux's 128 KiB limit on one environment string for the job's packed variables.
_JOB_ENV_MAX_BYTES = 120 * 1024


def build_gym_host_spec(
    cfg: SandboxedGymServeConfig,
    broker: BrokerEndpoint,
) -> GymHostSpec:
    sandbox = cfg.sandbox
    broker_host = broker.host
    parsed = urlparse(broker.url)
    if parsed.hostname and not parsed.hostname.replace(".", "").isdigit():
        broker_host = parsed.hostname

    dataset_path = None
    dataset_mount = None
    if sandbox.dataset_pvc_claim:
        dataset_path = sandbox.dataset_mount_path
        dataset_mount = GymHostVolumeMount(
            pvc_claim=sandbox.dataset_pvc_claim,
            sub_path=sandbox.dataset_sub_path,
            mount_path=sandbox.dataset_mount_path,
            read_only=True,
        )

    gym_global = apply_sandbox_runtime_defaults(cfg.gym_global_config)
    # What the platform sets for the host. The job's own variables are kept apart: see below.
    bootstrap_extra = {GYM_GLOBAL_CONFIG_ENV_KEY: json.dumps(gym_global, sort_keys=True)}
    if cfg.environment_path is not None:
        # The mount path is ``/job/environment`` with or without a FileSet. This flag is how the
        # host distinguishes a required package from an image-bundled tree at the same path.
        bootstrap_extra[ENVIRONMENT_PACKAGE_REQUIRED_ENV_KEY] = "true"
    if cfg.environment_offline:
        bootstrap_extra[ENVIRONMENT_OFFLINE_ENV_KEY] = "true"
    if cfg.reuse_image_gym_install:
        bootstrap_extra[REUSE_IMAGE_GYM_INSTALL_ENV_KEY] = "true"
    if sandbox.allow_internet:
        # The host forces UV_OFFLINE=1 for a wheels-v1 install unless the variable is already
        # set. allow_internet is the operator opt-in, so the payload sets 0 here and the host
        # leaves it. Assigned after host_env so a job cannot keep uv offline once the operator
        # opened the index.
        bootstrap_extra[UV_OFFLINE_ENV_KEY] = "0"
    if sandbox.container_storage_bytes is not None:
        bootstrap_extra[STORAGE_SIZE_ENV] = str(sandbox.container_storage_bytes)
    if sandbox.container_storage_discard:
        bootstrap_extra[STORAGE_DISCARD_ENV] = "1"
    # The setup reads these from the container's environment, which a job's variables never reach. A job
    # setting them anyway would only be seen by Gym, as values the setup never used.
    # Likewise the agent bundle's executable, which the host provider sets: from the job, it would choose what
    # the host checks, or skip the check.
    # The host image owns the file appended to Gym's runtime dependency constraints.
    reserved = {STORAGE_SIZE_ENV, STORAGE_DISCARD_ENV, AGENT_EXECUTABLE_ENV_KEY, HOST_OVERRIDES_ENV_KEY}
    claimed = sorted(reserved.intersection(cfg.host_env))
    if claimed:
        raise ValueError(f"the job's environment must not set {', '.join(claimed)}; the platform sets them")
    bootstrap_env = build_bootstrap_env(
        cfg.job_id,
        cfg.environment_path or sandbox.env_mount_path,
        sandbox.work_mount_path,
        broker.url,
        broker.token,
        sandbox.max_request_bytes,
        sandbox.max_response_bytes,
        dataset_path=dataset_path,
        rollout_deadline_s=sandbox.rollout_timeout_s,
        # The job's variables first, so they cannot displace anything the platform sets; this also puts
        # them through the same checks (reserved names, OpenSandbox credentials).
        extra={**cfg.host_env, **bootstrap_extra},
    )
    # The job's variables then leave the container's environment for one encoded variable, which the host
    # applies only after its privileged setup. As the container's environment they would reach every
    # process that starts as root first: a job's PATH or LD_PRELOAD would choose what root runs.
    if JOB_ENV_ENV_KEY in cfg.host_env:
        raise ValueError(f"the job's environment must not set {JOB_ENV_ENV_KEY}; the platform uses it")
    job_env = {name: bootstrap_env.pop(name) for name in cfg.host_env if name not in bootstrap_extra}
    if job_env:
        encoded = encode_job_env(job_env)
        # Linux caps one environment string at 128 KiB (MAX_ARG_STRLEN); past it the container can't start at all.
        if len(JOB_ENV_ENV_KEY) + 1 + len(encoded) > _JOB_ENV_MAX_BYTES:
            raise ValueError(
                f"the job's environment variables take {len(encoded)} bytes encoded; "
                f"the Gym host accepts at most {_JOB_ENV_MAX_BYTES - len(JOB_ENV_ENV_KEY) - 1}"
            )
        bootstrap_env[JOB_ENV_ENV_KEY] = encoded

    egress_allow = collect_gym_host_egress_allows(
        configured=sandbox.network_policy.egress_allow,
        broker_host=broker_host,
        broker_port=broker.port,
        base_urls=list(cfg.policy_base_urls),
        extra=cfg.egress_extra,
    )

    return GymHostSpec(
        job_id=cfg.job_id,
        runtime_image=sandbox.image,
        environment_mount=GymHostVolumeMount(
            pvc_claim=sandbox.environment_pvc_claim,
            sub_path=sandbox.environment_sub_path,
            mount_path=sandbox.env_mount_path,
            read_only=True,
        ),
        dataset_mount=dataset_mount,
        workspace_mount=GymHostVolumeMount(
            pvc_claim=sandbox.workspace_pvc_claim,
            sub_path=sandbox.workspace_sub_path,
            mount_path=sandbox.work_mount_path,
            read_only=False,
        ),
        egress_allow=egress_allow,
        bootstrap_env=bootstrap_env,
        max_request_bytes=sandbox.max_request_bytes,
        max_response_bytes=sandbox.max_response_bytes,
        ttl_s=sandbox.ttl_s,
        ready_timeout_s=sandbox.ready_timeout_s,
        resources=sandbox.resources,
        runtime_http_port=sandbox.runtime_http_port,
        rollout_protocol=sandbox.rollout_protocol,
        allow_internet=sandbox.allow_internet,
        public_dns_allow=sandbox.network_policy.public_dns_allow,
        resolver_addresses=sandbox.network_policy.resolver_addresses,
        # Leave an omitted entrypoint provider-specific: Docker preserves the runtime image CMD,
        # while OpenSandbox must supply the standard Gym-host command explicitly because its SDK
        # otherwise starts a persistent-sandbox keepalive. Avoid resolving scripts from this
        # orchestrator container and handing those paths to a different runtime image.
        entrypoint=(tuple(sandbox.entrypoint) if sandbox.entrypoint else None),
    )


def _unscored(example: dict[str, Any], reason: str) -> dict[str, Any]:
    """Carry only the dispatched identity. A lost reply gives no evidence of execution."""
    row = {k: example[k] for k in ("_ng_task_index", "_ng_rollout_index", "_ng_rollout_id") if k in example}
    row["_ng_failure_class"] = reason
    if reason == "skipped":
        row["_ng_omitted"] = True
    return row


def _check_reply(example: dict[str, Any], results: list[Any]) -> None:
    """Reject a reply, or a collector record inside it, that belongs to another rollout."""
    if len(results) != 1 or not isinstance(results[0], dict):
        raise ValueError("Expected one result per bounded rollout")
    reply = results[0]
    merged = reply.get("_nhx_collector_record")
    for key in ("_ng_task_index", "_ng_rollout_index", "_ng_rollout_id"):
        value = reply.get(key)
        if key in example and (type(value) is not type(example[key]) or value != example[key]):
            raise ValueError("Conflicting rollout identity")
        if isinstance(merged, dict) and (type(merged.get(key)) is not type(value) or merged.get(key) != value):
            raise ValueError("Conflicting collector identity")


class SandboxedGymSession:
    """Live broker + host session. ``arun_rollouts`` / ``run_rollouts`` return raw Gym host results."""

    def __init__(
        self,
        *,
        cfg: SandboxedGymServeConfig,
        broker_server: EpisodeBroker,
        broker: BrokerEndpoint,
        host_provider: SandboxedGymHostProvider,
        host: GymHostHandle,
        orchestrator_url: str | None = None,
        async_runner: _SessionAsyncRunner | None = None,
    ) -> None:
        self.cfg = cfg
        self._broker_server = broker_server
        self.shutdown_complete = False
        self.broker = broker
        self._host_provider = host_provider
        self.host = host
        self.orchestrator_url = orchestrator_url
        self._async_runner = async_runner
        self._rollout_timeout_s = float(cfg.sandbox.rollout_timeout_s)
        self._max_request_bytes = cfg.sandbox.max_request_bytes
        self._max_response_bytes = cfg.sandbox.max_response_bytes
        self._clock = time.monotonic
        self._chunk_size = cfg.sandbox.rollout_chunk_size
        self._max_in_flight = cfg.sandbox.rollout_max_in_flight
        self._max_attempts = cfg.sandbox.rollout_max_attempts
        self._retry_backoff_s = float(cfg.sandbox.rollout_retry_backoff_s)
        self._rollout_protocol = cfg.sandbox.rollout_protocol
        self._results_wait_s = float(cfg.sandbox.rollout_results_wait_s)

    def descriptor(
        self, *, mode: str | None = None, orchestrator_url: str | None = None
    ) -> SandboxedGymSessionDescriptor:
        url = orchestrator_url if orchestrator_url is not None else self.orchestrator_url
        serve_mode = mode or self.cfg.serve_mode
        return SandboxedGymSessionDescriptor(
            job_id=self.cfg.job_id,
            mode=serve_mode,  # ty: ignore[invalid-argument-type]
            orchestrator_url=url,
            health_url=self.host.health_url,
            rollout_url=(f"{url.rstrip('/')}/rollouts/run" if url else self.host.rollout_url),
            headers=dict(self.host.headers),
            broker_url=self.broker.url,
            broker_token=self.broker.token,
            rollout_auth_token=self.cfg.rollout_auth_token,
        )

    def list_entries(self) -> dict[str, list[str]]:
        """Entries the host's Gym stack spawned, for NeMo-RL's route coverage check."""
        parsed = urlparse(self.host.health_url)
        # OpenSandbox's server proxy puts a sandbox prefix on health_url. Replacing the
        # whole path with /entries would ask the proxy root instead of this sandbox.
        path = parsed.path.rstrip("/")
        if path.endswith("/health"):
            path = f"{path[: -len('health')]}entries"
        else:
            path = "/entries"
        url = urlunsplit((parsed.scheme, parsed.netloc, path, "", ""))
        try:
            with open_host(self.host, url, timeout=30) as response:
                body = json.loads(response.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            raise RuntimeError(f"gym host /entries failed: HTTP {exc.code} {_error_body(exc) or ''}") from exc
        entries = body.get("entries") if isinstance(body, dict) else None
        if not isinstance(entries, dict):
            raise RuntimeError("gym host /entries did not return an entries object")
        return {str(name): [str(kind) for kind in kinds] for name, kinds in entries.items()}

    def run_rollouts(self, examples: list[dict[str, Any]]) -> list[Any]:
        """Blocking form of :meth:`arun_rollouts`."""
        return run_coro_sync(self.arun_rollouts(examples))

    async def arun_rollouts(
        self,
        examples: list[dict[str, Any]],
        *,
        on_results: Callable[[list[Any]], Awaitable[None]] | None = None,
    ) -> list[Any]:
        """Run ``examples`` on the host as bounded concurrent chunks.

        ``on_results`` receives each chunk's results as the chunk returns, for progress reporting. With an
        admission window it also receives the failure row of a rollout that got no reply, but not skipped rows.
        A callback that raises is logged and never fails the batch.

        Results are not in input order and never have been -- Gym yields through
        ``as_completed``. Attribution travels on each result as ``_ng_task_index`` /
        ``_ng_rollout_index``; see ``_with_row_identity`` in the host runtime.

        Cancelling the awaiting task stops the batch: queued chunks are never sent and retry
        backoffs end. A chunk already in flight finishes its HTTP call in its worker thread.
        """
        if not examples:
            raise ValueError("rollout batch must not be empty")

        routes = getattr(self._broker_server, "model_routes", None)
        if isinstance(routes, ModelRoutes):
            bindings = {row["image"]: row["_ng_rollout_id"] for row in examples}
            if len(bindings) != len(examples):
                raise ValueError("Expected one private rollout per task image")
            routes.register(bindings)
        return await self._post_all_chunks(examples, on_results)

    async def _post_all_chunks(
        self,
        examples: list[dict[str, Any]],
        on_results: Callable[[list[Any]], Awaitable[None]] | None = None,
    ) -> list[Any]:
        chunks = [examples[start : start + self._chunk_size] for start in range(0, len(examples), self._chunk_size)]
        window = self.cfg.sandbox.rollout_admission_window_s
        if window is not None:
            return await self._run_slots(chunks, on_results, self._clock() + window)
        semaphore = asyncio.Semaphore(self._max_in_flight)
        # return_exceptions so one chunk failing does not leave the others running detached.
        parts = await asyncio.gather(
            *(
                self._post_chunk_with_retries(index, chunk, len(chunks), semaphore, on_results)
                for index, chunk in enumerate(chunks)
            ),
            return_exceptions=True,
        )
        failures = [part for part in parts if isinstance(part, BaseException)]
        # A failure that is not a transport error is a bug in this process, not a report about
        # the sandbox. Re-raised as itself: wrapping it would give it a plausible retryable/origin
        # and hide the stack that explains it.
        for failure in failures:
            if not isinstance(failure, RolloutTransportError):
                raise failure
        if failures:
            whole_batch = (
                " Every chunk failed, so the sandbox itself is the likelier cause than any one request."
                if len(failures) == len(chunks) > 1
                else ""
            )
            raise RolloutTransportError(
                f"{len(failures)} of {len(chunks)} rollout chunk(s) failed for this batch of "
                f"{len(examples)} example(s).{whole_batch} First failure: {failures[0]}",
                retryable=False,
                origin=getattr(failures[0], "origin", "proxy"),
            ) from failures[0]
        return [item for part in parts if not isinstance(part, BaseException) for item in part[0]]

    async def _run_slots(
        self,
        chunks: list[list[dict[str, Any]]],
        on_results: Callable[[list[Any]], Awaitable[None]] | None,
        cutoff: float,
    ) -> list[Any]:
        """Run each slot as one ``worker`` coroutine that sends one row at a time.

        ``worker`` retires its own slot by returning, after a lost reply or one that does not show the slot is free.
        A row refused before it was sent leaves the slot free.
        Nothing starts a replacement, so the slot stays unused for the rest of the call.
        """
        if self._chunk_size != 1 or self._max_attempts != 1:
            raise ValueError("Bounded rollout admission requires one row and one attempt per POST")
        pending = iter(enumerate(chunks))
        semaphore = asyncio.Semaphore(self._max_in_flight)
        rows: list[Any] = []
        stopped = False

        async def worker() -> None:
            nonlocal stopped
            # The window limits only when a row starts. A row already sent runs to its own timeout.
            while not stopped and self._clock() < cutoff:
                item = next(pending, None)
                if item is None:
                    return
                index, chunk = item
                label = f"chunk {index + 1}/{len(chunks)}"
                try:
                    results, slot_is_free = await self._post_chunk_with_retries(
                        index, chunk, len(chunks), semaphore, on_results
                    )
                except RolloutTransportError as exc:
                    if not exc.sent:
                        # The host never saw it, so the slot is still free.
                        rows.append({**_unscored(chunk[0], "request_too_large"), "_ng_failure_message": str(exc)})
                        await self._report(on_results, rows[-1:], label)
                        continue
                    # The host can still be running this task. Never resend it or refill this slot.
                    LOGGER.warning("rollout lost its reply; retiring its slot: %s", exc)
                    rows.append(_unscored(chunk[0], "unconfirmed_collection"))
                    await self._report(on_results, rows[-1:], label)
                    return
                except Exception:
                    # Not a transport failure, such as a reply for another row. Stop every worker from
                    # sending more; the error is raised once the rows in flight return.
                    stopped = True
                    raise
                rows.extend(results)
                # The reply is kept either way. Only one that shows the slot is free lets it take another row.
                if not slot_is_free:
                    return

        outcomes = await asyncio.gather(
            *(worker() for _ in range(min(self._max_in_flight, len(chunks)))), return_exceptions=True
        )
        for outcome in outcomes:
            if isinstance(outcome, BaseException):
                raise outcome
        # Preserve the SDK's one-trial-per-input contract when the window or slots run out.
        rows.extend(_unscored(chunk[0], "skipped") for _, chunk in pending)
        return rows

    async def _post_chunk_with_retries(
        self,
        index: int,
        chunk: list[dict[str, Any]],
        total: int,
        semaphore: asyncio.Semaphore,
        on_results: Callable[[list[Any]], Awaitable[None]] | None = None,
    ) -> tuple[list[Any], bool]:
        label = f"chunk {index + 1}/{total}"
        # One id for every attempt at this chunk: with the async protocol, a resend under the same id is the
        # same batch on the host rather than a second run of it.
        request_id = uuid.uuid4().hex
        # Held across retries and their backoff: a failed attempt may still be running on the host, such as an
        # async batch whose submit answer was lost, so freeing its slot could put more chunks in flight than
        # rollout_max_in_flight allows.
        async with semaphore:
            results = await self._attempt_chunk(label, chunk, request_id)
        bounded = self.cfg.sandbox.rollout_admission_window_s is not None
        if bounded:
            _check_reply(chunk[0], results)
        # A success without a reward does not free its slot yet.
        slot_is_free = bounded and (
            (outcome := rollout_outcome(results[0])) is RolloutOutcome.NOT_SENT
            or (outcome is RolloutOutcome.COMPLETED and results[0].get("reward") is not None)
            or (outcome is RolloutOutcome.FAILED and failed_rollout_ended(results[0]))
        )
        await self._report(on_results, results, label)
        return results, slot_is_free

    @staticmethod
    async def _report(
        on_results: Callable[[list[Any]], Awaitable[None]] | None, results: list[Any], label: str
    ) -> None:
        if on_results is None:
            return
        try:
            await on_results(results)
        except Exception:
            LOGGER.warning("rollout %s: could not report its results' progress", label, exc_info=True)

    async def _send_bounded(self, send: Callable[[], list[Any]]) -> list[Any]:
        """Send one bounded row at once, and give up on it if the host stops answering.

        In the shared default pool it could wait for a thread and go out after the window closed or the run
        stopped. The deadline is kept here because the request's own timeouts restart with every byte or poll.
        """
        limit_s = self._rollout_timeout_s + _LOST_REPLY_GRACE_S
        try:
            async with asyncio.timeout(limit_s) as deadline:
                return await _run_in_daemon_thread(send)
        except TimeoutError as exc:
            if not deadline.expired():
                raise
            raise RolloutTransportError(
                f"no reply within {limit_s:g}s: the host stopped answering",
                # Safe to resend only under an async request id. It also makes the caller release the batch.
                retryable=self._rollout_protocol == "async",
                origin="proxy",
            ) from exc

    async def _attempt_chunk(self, label: str, chunk: list[dict[str, Any]], request_id: str) -> list[Any]:
        """Send one chunk, retrying what's retryable up to ``rollout_max_attempts`` times."""

        def send() -> list[Any]:
            if self._rollout_protocol == "async":
                return self._post_chunk_async(chunk, request_id)
            return self._post_chunk(chunk)

        for attempt in range(1, self._max_attempts + 1):
            # Logged before the POST, so the line appears when the chunk actually goes out. The completion log
            # below is reached only by a chunk that came back, which leaves a stalled batch -- the failure this
            # transport exists to survive -- with nothing in the log at all.
            LOGGER.info(
                "rollout %s: POST %d example(s)%s",
                label,
                len(chunk),
                "" if attempt == 1 else f" (attempt {attempt}/{self._max_attempts})",
            )
            started = time.monotonic()
            try:
                context = contextvars.copy_context()
                if self.cfg.sandbox.rollout_admission_window_s is not None:
                    results = await self._send_bounded(functools.partial(context.run, send))
                else:
                    results = await asyncio.get_running_loop().run_in_executor(None, context.run, send)
            except RolloutTransportError as exc:
                if not exc.retryable or attempt == self._max_attempts:
                    if self._rollout_protocol == "async" and (exc.retryable or attempt > 1):
                        # A submit whose answer was lost may have started a batch nobody will collect, so
                        # release it: after answers that were all lost, or a lost answer and then a refusal.
                        # An id the host never saw is ignored, and one already acknowledged is acknowledged
                        # again harmlessly.
                        await self._release_unconfirmed(request_id)
                    raise RolloutTransportError(
                        f"rollout {label} ({len(chunk)} example(s)) failed after {attempt} attempt(s): {exc}",
                        retryable=exc.retryable,
                        origin=exc.origin,
                        sent=exc.sent,
                    ) from exc
                backoff = self._retry_backoff_s * attempt
                LOGGER.warning(
                    "rollout %s attempt %d/%d failed (%s); retrying in %.1fs: %s",
                    label,
                    attempt,
                    self._max_attempts,
                    exc.origin,
                    backoff,
                    exc,
                )
                await asyncio.sleep(backoff)
                continue
            LOGGER.info("rollout %s: %d result(s) in %.1fs", label, len(results), time.monotonic() - started)
            return results
        raise AssertionError("unreachable: the loop either returns or raises")

    def _ensure_request_fits(self, body: bytes) -> None:
        """Refuse a request the host would refuse anyway, before it is sent."""
        if len(body) > self._max_request_bytes:
            raise RolloutTransportError(
                f"rollout request exceeds max_request_bytes ({len(body)} > {self._max_request_bytes}); "
                f"lower sandbox.rollout_chunk_size",
                retryable=False,
                origin="client",
                sent=False,
            )

    def _post_chunk(self, chunk: list[dict[str, Any]]) -> list[Any]:
        body = _json_bytes({"examples": chunk})
        self._ensure_request_fits(body)
        started = time.monotonic()
        try:
            with open_host(
                self.host,
                self.host.rollout_url,
                method="POST",
                data=body,
                headers={"Content-Type": "application/json"},
                timeout=self._rollout_timeout_s,
            ) as response:
                payload = response.read()
        except urllib.error.HTTPError as exc:
            body = _error_body(exc)
            if body is None:
                # The body is what says whether the proxy gave up or the host is still working, and this request
                # has no id to deduplicate a resend against, so a resend could run the examples a second time.
                raise self._in_transit_error(
                    f"HTTP {exc.code}, and its body could not be read", chunk, started, retryable=False
                ) from exc
            raise self._transport_error(body, exc.code, chunk, started) from exc
        except urllib.error.URLError as exc:
            # Raised before any response headers arrived, so the host almost certainly never began
            # this chunk. Safe to retry.
            raise self._in_transit_error(str(exc.reason), chunk, started, retryable=True) from exc
        except (OSError, http.client.HTTPException) as exc:
            # The body died mid-read: a reset, a truncated response, a socket timeout. The heartbeat
            # holds this connection open for the length of a batch, so there is far more of it to
            # interrupt than there used to be, and none of it arrives as a URLError.
            #
            # Deliberately NOT retryable. Reaching a body means the host answered, which it only
            # does after `submit_rollouts` has started the work -- and it has no request id to
            # deduplicate against, so a retry runs the same examples a second time while the first
            # is still going. Duplicated generation and duplicated environment side effects are a
            # worse outcome than a failed chunk, and only the host can make this safe.
            raise self._in_transit_error(f"{type(exc).__name__}: {exc}", chunk, started, retryable=False) from exc
        if len(payload) > self._max_response_bytes:
            raise RolloutTransportError(
                f"rollout response exceeds max_response_bytes ({len(payload)} > {self._max_response_bytes})",
                retryable=False,
                origin="client",
            )
        return self._decode_results(payload, time.monotonic() - started)

    def _post_chunk_async(self, chunk: list[dict[str, Any]], request_id: str) -> list[Any]:
        """Run one chunk through the host's ``/rollouts/submit`` and ``/rollouts/results``.

        Unlike ``_post_chunk``, no request here outlives a results wait, and every one is safe to send again:
        the host keeps the batch under ``request_id`` and holds its result until it is acknowledged. A submit
        whose answer was lost is retried under the same id, which the host treats as the batch already running.

        Once the host has accepted the batch, only the results request is retried. Submitting again then would
        hide a host that restarted and lost the batch: its empty registry would take the same id as new work and
        run the chunk a second time, where asking for results gets the ``unknown`` that reports the loss.

        That leaves one case where a chunk can run twice: the host restarts between a lost submit answer and its
        retry. It is accepted. The host keeps its record of batches only in memory and nothing restarts it, so
        the batch died with it and running again is the only way to get a result. A restart also takes far
        longer than the retry backoff, so the retry finds no host at all.
        """
        body = _json_bytes({"request_id": request_id, "examples": chunk})
        self._ensure_request_fits(body)
        submit_url, results_url = self._async_urls()
        started = time.monotonic()
        self._async_call(submit_url, body, timeout=60, submit=True)

        # Accepted, so this id is never submitted again. Acknowledged on every way out, a failure included, so
        # the host releases the batch's slot rather than holding it until the job ends.
        try:
            response, size = self._wait_for_result(results_url, request_id, started)
        finally:
            self._acknowledge(results_url, request_id)
        if size > self._max_response_bytes:
            raise RolloutTransportError(
                f"rollout response exceeds max_response_bytes ({size} > {self._max_response_bytes})",
                retryable=False,
                origin="client",
            )
        return self._results_from(response)

    def _wait_for_result(self, results_url: str, request_id: str, started: float) -> tuple[Any, int]:
        """Ask for the batch's result until it arrives. Returns the decoded response and the answer's size.

        A failed request is asked again until the chunk's deadline, however many fail in a row: the batch is
        already running, so an outage only delays its result. Every error raised here is therefore final.
        """
        # The host gives up on the batch at rollout_timeout_s and reports it as deadline_exceeded; the extra
        # wait leaves room for that report to arrive before this side stops asking.
        give_up_at = started + self._rollout_timeout_s + 2 * self._results_wait_s
        poll = _json_bytes({"ids": [request_id], "ack": [], "wait_s": self._results_wait_s})
        failures = 0
        last_failure: RolloutTransportError | None = None
        while time.monotonic() <= give_up_at:
            try:
                # The timeout covers the host's wait plus the round trip.
                raw = self._async_call(results_url, poll, timeout=self._results_wait_s + 30)
            except RolloutTransportError as exc:
                if not exc.retryable:
                    raise
                failures += 1
                last_failure = exc
                LOGGER.warning("rollout %s: results request failed (%d), asking again: %s", request_id, failures, exc)
                # Capped, so a long outage is still rechecked about as often as a results wait.
                time.sleep(min(self._retry_backoff_s * failures, self._results_wait_s))
                continue
            failures, last_failure = 0, None
            response = self._result_for(raw, request_id)
            if response is not None:
                return response, len(raw)

        if last_failure is not None:
            raise RolloutTransportError(
                f"rollout {request_id} got no result within {self._rollout_timeout_s:g}s: the host stopped "
                f"answering ({failures} results request(s) in a row failed, the last with: {last_failure})",
                retryable=False,
                origin=last_failure.origin,
            )
        raise RolloutTransportError(
            f"rollout {request_id} reported no result within {self._rollout_timeout_s:g}s although the host "
            f"should have ended it as deadline_exceeded by then; its deadline is likely set longer than "
            f"sandbox.rollout_timeout_s",
            retryable=False,
            origin="sandbox",
        )

    def _async_urls(self) -> tuple[str, str]:
        """``/rollouts/submit`` and ``/rollouts/results`` beside the host's ``/rollouts/run``.

        Derived from the rollout URL rather than the host's address, so a proxy's path prefix in front of the
        host carries over.
        """
        url = self.host.rollout_url
        suffix = "/rollouts/run"
        if not url.endswith(suffix):
            raise RolloutTransportError(
                f"cannot derive the async rollout URLs from {url}: it does not end in {suffix}",
                retryable=False,
                origin="client",
            )
        base = url.removesuffix(suffix)
        return f"{base}/rollouts/submit", f"{base}/rollouts/results"

    def _async_call(self, url: str, body: bytes, *, timeout: float, submit: bool = False) -> bytes:
        """POST ``body`` to an async rollout route and return the response body.

        Transport failures are retryable here, unlike in ``_post_chunk``: both routes are safe to resend.
        """
        try:
            with open_host(
                self.host, url, method="POST", data=body, headers={"Content-Type": "application/json"}, timeout=timeout
            ) as response:
                return response.read()
        except urllib.error.HTTPError as exc:
            raise _async_http_error(url, exc, submit=submit) from exc
        except (urllib.error.URLError, OSError, http.client.HTTPException) as exc:
            raise RolloutTransportError(
                f"{url} failed in transit: {type(exc).__name__}: {exc}", retryable=True, origin="proxy"
            ) from exc

    @staticmethod
    def _result_for(raw: bytes, request_id: str) -> Any | None:
        """The finished batch's decoded response from a results answer, or None while it is still running.

        The host always sends the response as a JSON object, so None never stands for a finished batch.
        """
        try:
            answer = json.loads(raw.decode("utf-8"))
            results, unknown = answer["results"], answer["unknown"]
            if not isinstance(results, list) or not isinstance(unknown, list):
                raise TypeError("results and unknown must be lists")
        except (UnicodeDecodeError, ValueError, KeyError, TypeError) as exc:
            raise RolloutTransportError(
                f"the Gym host answered /rollouts/results with something that is not a results object: {exc}",
                retryable=False,
                origin="sandbox",
            ) from exc
        for item in results:
            if isinstance(item, dict) and item.get("request_id") == request_id:
                return item.get("response")
        if request_id in unknown:
            # Only an acknowledgement or a restart removes a batch, and this side has not acknowledged it.
            raise RolloutTransportError(
                f"the Gym host has no record of rollout {request_id}; it most likely restarted and lost the batch",
                retryable=False,
                origin="sandbox",
            )
        return None

    async def _release_unconfirmed(self, request_id: str) -> None:
        """Run ``_acknowledge_unconfirmed``, but give up if the host never finishes answering it."""
        context = contextvars.copy_context()
        release = functools.partial(self._acknowledge_unconfirmed, request_id)
        try:
            async with asyncio.timeout(_RELEASE_TIMEOUT_S):
                await _run_in_daemon_thread(functools.partial(context.run, release))
        except TimeoutError:
            LOGGER.warning("rollout %s: gave up releasing its batch after %gs", request_id, _RELEASE_TIMEOUT_S)

    def _acknowledge_unconfirmed(self, request_id: str) -> None:
        """Release a batch whose submit never got an answer, which the host may or may not have accepted."""
        try:
            _, results_url = self._async_urls()
            self._acknowledge(results_url, request_id)
        except Exception:
            # Cleanup must not replace the failure that sent us here.
            LOGGER.warning("rollout %s: could not release its batch", request_id, exc_info=True)

    def _acknowledge(self, results_url: str, request_id: str) -> None:
        """Tell the host it can drop the batch's result.

        One attempt, logged on failure: an unacknowledged result only holds memory on the host until the job ends.
        """
        try:
            self._async_call(results_url, _json_bytes({"ids": [], "ack": [request_id], "wait_s": 0}), timeout=30)
        except RolloutTransportError as exc:
            LOGGER.warning("rollout %s: could not acknowledge its result: %s", request_id, exc)

    def _in_transit_error(
        self, detail: str, chunk: list[dict[str, Any]], started: float, *, retryable: bool
    ) -> RolloutTransportError:
        elapsed = time.monotonic() - started
        return RolloutTransportError(
            f"rollout POST to {self.host.rollout_url} failed after {elapsed:.1f}s for "
            f"{len(chunk)} example(s): {detail}; {_transit_failure_hint(elapsed)}",
            retryable=retryable,
            origin="proxy",
        )

    def _transport_error(
        self, body: str, status: int, chunk: list[dict[str, Any]], started: float
    ) -> RolloutTransportError:
        """Classify a non-2xx response by who produced it."""
        elapsed = time.monotonic() - started
        reported = _sandbox_reported_error(body)
        if reported is not None:
            # The host answered, so the environment failed: deterministic, and a retry only
            # spends generation time to reach the same place.
            return RolloutTransportError(
                f"the sandboxed environment failed this rollout after {elapsed:.1f}s for "
                f"{len(chunk)} example(s) (HTTP {status} from {self.host.rollout_url}): {reported}",
                retryable=False,
                origin="sandbox",
            )
        proxy_reported = _proxy_reported_error(body)
        if proxy_reported is not None:
            # The proxy answered with its own envelope, so it has already given up.
            return RolloutTransportError(
                f"rollout POST was rejected by the sandbox proxy with HTTP {status} after "
                f"{elapsed:.1f}s for {len(chunk)} example(s) to {self.host.rollout_url}: "
                f"{proxy_reported}; {_transit_failure_hint(elapsed)}",
                retryable=False,
                origin="proxy",
            )
        return RolloutTransportError(
            f"rollout POST was rejected in transit with HTTP {status} after {elapsed:.1f}s for "
            f"{len(chunk)} example(s) to {self.host.rollout_url}; {_transit_failure_hint(elapsed)}. "
            f"Body: {body[:512]}",
            retryable=True,
            origin="proxy",
        )

    def _decode_results(self, payload: bytes, elapsed: float | None = None) -> list[Any]:
        try:
            # Strict, and caught rather than avoided: errors="replace" would let a body with one
            # corrupt byte still parse, handing the caller U+FFFD where the host wrote data.
            body = payload.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise RolloutTransportError(
                f"the sandboxed Gym host returned a body that is not UTF-8 ({exc})",
                retryable=False,
                origin="sandbox",
            ) from exc
        if not body:
            if elapsed is not None and elapsed < MIN_PROXY_CUTOFF_S:
                raise RolloutTransportError(
                    f"the sandboxed Gym host answered and then sent nothing in {elapsed:.1f}s -- "
                    f"too fast to have been cut in transit, so it died before it could write; "
                    f"check whether the sandbox was OOMKilled or evicted",
                    retryable=False,
                    origin="sandbox",
                )
            raise RolloutTransportError(
                "the sandboxed Gym host sent no body at all"
                + (f" in {elapsed:.1f}s" if elapsed is not None else "")
                + " -- nothing was ever written. Either it died before writing anything (check the "
                "sandbox for an OOMKill or an eviction), or its image predates the rollout "
                "heartbeat and the proxy cut the silent request at its own cap (check "
                "sandbox.image). A dropped connection and a truncated one are indistinguishable "
                "to this client",
                retryable=False,
                origin="sandbox",
            )
        if not body.strip():
            raise RolloutTransportError(
                f"the sandboxed Gym host answered and then stopped without sending a result "
                f"envelope ({len(payload)} byte(s) of heartbeat, then silence); it most likely "
                f"died mid-batch -- check whether the sandbox was OOMKilled or evicted",
                retryable=False,
                origin="sandbox",
            )
        try:
            # The host heartbeats leading whitespace while a batch runs; json tolerates it.
            decoded = json.loads(body)
        except (ValueError, RecursionError) as exc:
            # A *non-empty* malformed body is a broken response contract, not a transport blip, so
            # it must not be retried into looking like one. Wider than JSONDecodeError because json
            # also refuses input outright -- the integer-digit limit, deep nesting -- and narrowing
            # this back lets those leave unclassified.
            raise RolloutTransportError(
                f"the sandboxed Gym host returned a body that is not JSON ({exc}); first 200 bytes: {body[:200]!r}",
                retryable=False,
                origin="sandbox",
            ) from exc
        return self._results_from(decoded)

    @staticmethod
    def _results_from(decoded: Any) -> list[Any]:
        """The results list from a decoded response, or the failure it reports.

        Separate from ``_decode_results`` so the async protocol, which receives the response already parsed
        inside its results answer, classifies it the same way without parsing it a second time.
        """
        if isinstance(decoded, dict) and "error" in decoded:
            if isinstance(decoded["error"], dict) and decoded["error"].get("code") == "invalid_rollout_evidence":
                raise InvalidRolloutEvidence("Host rejected rollout identity")
            # A 200 carrying an error: the host had already committed its status line when it
            # failed, so this is the only channel it had left.
            raise RolloutTransportError(
                f"the sandboxed Gym host reported {render_host_error(decoded['error'])}",
                retryable=False,
                origin="sandbox",
            )
        if isinstance(decoded, dict) and "results" in decoded:
            results = decoded["results"]
            if not isinstance(results, list):
                raise RolloutTransportError(
                    f"unexpected rollout response shape: 'results' is {type(results).__name__}, not a list",
                    retryable=False,
                    origin="sandbox",
                )
            return results
        if isinstance(decoded, list):
            return decoded
        raise RolloutTransportError(
            f"unexpected rollout response shape: {type(decoded).__name__}",
            retryable=False,
            origin="sandbox",
        )

    def shutdown(self) -> None:
        host_closed = False
        try:
            if self._async_runner is not None:
                self._async_runner.run(self._host_provider.destroy_host(self.host))
            else:
                run_coro_sync(self._host_provider.destroy_host(self.host))
            host_closed = True
        except Exception:
            LOGGER.exception("Failed to destroy sandboxed Gym host")
        finally:
            if self._async_runner is not None:
                self._async_runner.close()
        try:
            self._broker_server.shutdown()
            self.shutdown_complete = host_closed
        except Exception:
            LOGGER.exception("Failed to shut down episode broker")


class EpisodeBroker(Protocol):
    """All the orchestrator needs of a broker: somewhere to start it, and a way to stop it.

    Narrow on purpose -- anything added here couples the orchestrator to how a broker is hosted,
    which is the caller's choice to make.
    """

    def start(self) -> BrokerEndpoint: ...

    def shutdown(self) -> None: ...


def install_termination_cleanup(shutdown: Callable[[], object]) -> None:
    """Run ``shutdown`` when this process exits without it having been called.

    A process that owns a sandbox is the only thing that can name it. Ray tears an actor's worker
    down without running user teardown, so a job that is cancelled, evicted or preempted otherwise
    leaves its sandbox running until ttl_s. ``shutdown`` must tolerate being called twice: an
    ordinary exit runs it directly and then again from ``atexit``.

    For a process the caller owns -- an actor, a CLI. Not for a library embedded in someone else's
    host, whose signal handling is not ours to replace.

    Each call adds a hook. The signal handler runs every hook registered so far, so arming
    the job reaper and then the session teardown does not leave the reaper installed only
    on ``atexit``.
    """
    _TERMINATION_SHUTDOWNS.append(shutdown)
    register_atexit(shutdown)

    def _terminate(signum: int, _frame: FrameType | None) -> None:
        # Restored before the cleanup runs, not after: a second signal arriving mid-shutdown then
        # takes the default action and terminates, rather than re-entering this handler on top of
        # an in-flight destroy. Two SIGTERMs mean the sender wants the process gone.
        set_signal_handler(signum, signal.SIG_DFL)
        LOGGER.warning("received signal %s; destroying sandboxed Gym host before exit", signum)
        error: BaseException | None = None
        for hook in list(_TERMINATION_SHUTDOWNS):
            try:
                hook()
            except BaseException as exc:
                # Keep going so one failed teardown cannot spare a sandbox another hook owns.
                # The first error is re-raised after the rest have run.
                if error is None:
                    error = exc
        try:
            if error is not None:
                raise error
        finally:
            # Re-raised even if cleanup failed, so the exit status still reports the signal --
            # swallowing it would make a cancelled job look like a clean stop.
            kill(os.getpid(), signum)

    for signum in TERMINATION_SIGNALS:
        try:
            set_signal_handler(signum, _terminate)
        except ValueError:
            # Only the main thread may install handlers, and Ray does not promise to call an
            # actor method there. atexit still covers the ordinary exit.
            LOGGER.debug("cannot install a %s handler off the main thread", signum)


def install_job_sandbox_reaper(
    job_id: str,
    *,
    host_provider: str = "opensandbox",
    host_provider_options: Mapping[str, Any] | None = None,
) -> None:
    """Arm an ``atexit`` and termination-signal hook that reaps this job's sandboxes.

    Call it from the process the container runtime will signal, before the first
    sandbox is created. A later call for the same job id does nothing: replacing
    the signal handler would drop the hook the first call installed.
    """
    if not job_id:
        raise ValueError("sandbox reaper requires a job id")
    if job_id in _INSTALLED:
        return
    _INSTALLED.add(job_id)
    options = dict(host_provider_options or {})

    def _reap() -> None:
        job_reaper.refuse_creates(job_id)
        job_reaper.reap_job_sandboxes(job_id, host_provider=host_provider, host_provider_options=options)

    install_termination_cleanup(_reap)


class SandboxedGymOrchestrator:
    """Start episode broker, provision Gym host, return a live session."""

    def start(
        self,
        cfg: SandboxedGymServeConfig | Mapping[str, Any],
        *,
        broker: EpisodeBroker | None = None,
    ) -> SandboxedGymSession:
        """Bring up a session, hosting the broker in this process unless given one.

        The default hosts it on a background thread here, which suits a caller that rarely
        creates episodes -- an ordinary evaluation creates none. Pass a broker that runs
        elsewhere when they are created heavily: a SWE rollout crosses the broker on every
        ``exec``, and that traffic would otherwise contend for this process's GIL.

        A supplied broker is configured by its owner; ``cfg.episode_broker`` is not applied to it.
        """
        if not isinstance(cfg, SandboxedGymServeConfig):
            cfg = SandboxedGymServeConfig.model_validate(cfg)

        cfg.require_start_window()
        # Before the host exists, so a cancel during create still has a hook that can
        # name every sandbox for this job. The actor calls start(); RL does not arm this.
        install_job_sandbox_reaper(
            cfg.job_id,
            host_provider=cfg.host_provider,
            host_provider_options=cfg.sandbox.host_provider_options,
        )

        broker_server: EpisodeBroker = broker if broker is not None else EpisodeBrokerServer(cfg.broker_config())
        broker_endpoint = broker_server.start()

        # The broker is serving from here on, so every later failure has to release it --
        # including provider selection, which rejects an unknown name or a bad option. An
        # injected broker can be a Ray actor, which would otherwise outlive this process.
        try:
            host_spec = build_gym_host_spec(cfg, broker_endpoint)
            host_provider = get_host_provider(cfg.host_provider, cfg.sandbox.host_provider_options)
            # Use one loop for create, wait-ready, and destroy. A new asyncio.run() for
            # each call closes the SDK client that create_host just built.
            async_runner = _SessionAsyncRunner()
            host: GymHostHandle | None = None
            try:
                cfg.require_start_window()
                host = async_runner.run(host_provider.create_host(host_spec))
                routes = getattr(broker_server, "model_routes", None)
                if cfg.broker_config().private_model_routes and not isinstance(routes, ModelRoutes):
                    raise ValueError("Private model routes require a compatible broker")
                if isinstance(routes, ModelRoutes):
                    from sandboxed_gym.host.opensandbox import OpenSandboxGymHostProvider

                    if not isinstance(host_provider, OpenSandboxGymHostProvider):
                        raise ValueError("Private model routes require an OpenSandbox host")
                    routes.bind_host(async_runner.run(host_provider.model_address(host)))
                bootstrap_timeout_s = cfg.sandbox.bootstrap_timeout_s or cfg.sandbox.ready_timeout_s
                async_runner.run(host_provider.wait_ready(host, bootstrap_timeout_s))
            except Exception:
                if host is not None:
                    try:
                        async_runner.run(host_provider.destroy_host(host))
                    except Exception:
                        LOGGER.exception("Failed to destroy sandboxed Gym host after startup failure")
                async_runner.close()
                raise
        except Exception:
            # A supplied broker is the caller's code. Let its failure be logged rather than
            # replace the startup error that is the reason we are here.
            try:
                broker_server.shutdown()
            except Exception:
                LOGGER.exception("Failed to shut down episode broker after startup failure")
            raise

        return SandboxedGymSession(
            cfg=cfg,
            broker_server=broker_server,
            broker=broker_endpoint,
            host_provider=host_provider,
            host=host,
            async_runner=async_runner,
        )
