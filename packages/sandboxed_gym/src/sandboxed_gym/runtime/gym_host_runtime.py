# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""In-sandbox Gym host HTTP runtime (``GET /health``, ``POST /rollouts/run``).

Started inside the OpenSandbox job image via ``RunHelper`` + ``RolloutCollectionHelper``.
Reads ``NHX_GYM_GLOBAL_CONFIG`` from bootstrap env (same JSON as colocated Gym, minus Ray GCS).

Imports only the standard library, PyYAML, and ``nemo_gym`` at runtime: the module source
is injected verbatim into the sandbox image, where ``nemo_rl`` may not be importable.
"""

import asyncio
import atexit
import base64
import codecs
import collections
import collections.abc
import concurrent.futures
import hashlib
import importlib.machinery
import json
import math
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import traceback
import urllib.error
import urllib.request
import zipfile
from collections.abc import Callable
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from os import access
from os import close as os_close
from os import dup2 as os_dup2
from os import read as os_read
from pathlib import Path
from select import select
from subprocess import check_output
from subprocess import run as run_process
from sysconfig import get_path as python_install_path
from types import SimpleNamespace
from typing import Any

from sandboxed_gym.environment_package import (
    CUSTOM_AGENT_SUBDIR,
    CUSTOM_ENVIRONMENT_SERVER_SUBDIR,
    CUSTOM_RESOURCES_SERVER_SUBDIR,
    ENVIRONMENT_MANIFEST_FILENAME,
    OPERATOR_MODEL_SUBDIR,
    SERVER_INSTALL_MARKERS,
    SERVER_LOCKS_MARKER,
    SERVER_WHEELS_SUBDIR,
    WHEELS_V1_SUBDIR,
    AdapterWheelsV1Package,
    EnvironmentPackage,
    EnvironmentPackageError,
    WheelsV1Package,
    environment_inventory,
    inspect_environment_components,
    inspect_environment_namespaces,
    inventory_digest,
    load_environment_package,
    validate_environment_namespaces,
)
from sandboxed_gym.execd import EXECD_ACCESS_TOKEN_ENV
from sandboxed_gym.runtime.agent_bundle import (
    AGENT_BUNDLE_FEATURE,
    AGENT_EXECUTABLE_ENV_KEY,
    activate_agent_executable,
)
from sandboxed_gym.runtime.container_engine import prepare_container_engine
from sandboxed_gym.runtime.rollout_evidence import InvalidRolloutEvidence, RolloutEvidence, normalize

GYM_GLOBAL_CONFIG_ENV_KEY = "NHX_GYM_GLOBAL_CONFIG"
HOST_OVERRIDES_ENV_KEY = "NHX_GYM_HOST_OVERRIDES"
#: The job's own variables (``env_vars`` and resolved ``env_secrets``) as one JSON object. They travel
#: in this one variable rather than as the container's environment because everything that starts as
#: root in the sandbox, before the host drops to the container user, would otherwise run with them:
#: a job's ``PATH``, ``LD_PRELOAD`` or ``PYTHONPATH`` would choose what root executes. Base64, so that
#: Kubernetes, which expands ``$(NAME)`` in container variables, passes it through unchanged.
JOB_ENV_ENV_KEY = "NHX_GYM_JOB_ENV"


def encode_job_env(job_env: collections.abc.Mapping[str, str]) -> str:
    """The value of ``JOB_ENV_ENV_KEY`` carrying ``job_env``."""
    return base64.b64encode(json.dumps(dict(job_env), sort_keys=True).encode()).decode("ascii")


def decode_job_env(raw: str) -> dict[str, str]:
    """The job's variables from a ``JOB_ENV_ENV_KEY`` value."""
    job_env = json.loads(base64.b64decode(raw, validate=True))
    if not isinstance(job_env, dict) or not all(
        isinstance(name, str) and isinstance(value, str) for name, value in job_env.items()
    ):
        raise ValueError(f"{JOB_ENV_ENV_KEY} must carry a JSON object of strings")
    return job_env


#: Set by the orchestrator when the caller supplied an explicit ``environment_path`` (a FileSet).
#: ``NHX_ENVIRONMENT_PATH`` is also the host's environment *mount*, so it is ``/job/environment``
#: for image-bundled Gym too; this flag is how a missing ``nemo-environment.yaml`` becomes a
#: FileSet error instead of a silent fallback to the image-shipped environment.
ENVIRONMENT_PACKAGE_REQUIRED_ENV_KEY = "NHX_ENVIRONMENT_PACKAGE_REQUIRED"
ENVIRONMENT_OFFLINE_ENV_KEY = "NHX_ENVIRONMENT_OFFLINE"
REUSE_IMAGE_GYM_INSTALL_ENV_KEY = "NHX_REUSE_IMAGE_GYM_INSTALL"
HF_CACHE_DIRNAME = ".huggingface"
UV_CACHE_DIR_KEY = "uv_cache_dir"
UV_VENV_DIR_KEY = "uv_venv_dir"
# Writable /job/work subdirectory where wheels are installed for the running Gym host.
WHEELS_V1_INSTALL_SUBDIR = "wheels-v1-site-packages"
#: uv ends a failure with its reason; this many trailing stderr lines carry it into the error message.
_UV_FAILURE_REASON_LINES = 20
# Writable /job/work subdirectory Gym writes one `<rollout_id>.capture.jsonl` per rollout into.
# Under /job/work rather than beside the Gym tree because that is the one path the job image
# guarantees is writable by uid 1000; /opt is not, which is why gym_host.sh stages Gym to /tmp.
MODEL_CALL_CAPTURE_SUBDIR = "model-call-captures"
#: Gym global-config keys that turn per-model-call capture on. Off, a rollout reports one usage
#: block summed over the turn and no timing at all, so a trace projected from it has no per-call
#: spans -- which is the whole reason a caller wants the capture.
OBSERVABILITY_ENABLED_KEY = "observability_enabled"
MODEL_CALL_CAPTURE_DIR_KEY = "model_call_capture_dir"
#: Key this host attaches a rollout's captured model calls under, on the result it returns.
#: Namespaced so it cannot collide with a Gym field or an environment's own extras.
MODEL_CALLS_RESULT_KEY = "_nhx_model_calls"
# uv setting that points Gym's per-server dependency resolver at the staged wheelhouse.
UV_FIND_LINKS_ENV_KEY = "UV_FIND_LINKS"
# With any of Gym's ``INDEX_VARIABLES`` set, Gym installs a server's lock with ``uv pip install --no-deps``,
# which honors ``--find-links``; otherwise ``uv sync --locked`` reads only the uv cache.
UV_INDEX_ENV_KEYS = ("UV_INDEX", "UV_DEFAULT_INDEX", "UV_INDEX_URL", "UV_EXTRA_INDEX_URL")
UV_DEFAULT_INDEX_ENV_KEY = "UV_DEFAULT_INDEX"
DEFAULT_PACKAGE_INDEX_URL = "https://pypi.org/simple"
# Gym's config key; the name must match Gym's.
SKIP_VENV_IF_PRESENT_KEY = "skip_venv_if_present"
#: Server groups Gym nests under a config entry. Same list as NeMo-RL's
#: ``GYM_SERVER_TYPE_KEYS``. An entry is routable only when one of these groups
#: starts a process (its server config has an ``entrypoint``).
_SERVER_TYPE_KEYS = ("responses_api_agents", "responses_api_models", "resources_servers")
_CUSTOM_SERVER_SUBDIRS = (CUSTOM_RESOURCES_SERVER_SUBDIR, CUSTOM_AGENT_SUBDIR, CUSTOM_ENVIRONMENT_SERVER_SUBDIR)
COMPONENT_VENV_DIRNAME = ".venv"
COMPONENT_VENV_ROOT_SUBDIR = "gym_venvs"
UV_CACHE_FALLBACK_PREFIX = "uv_cache-"
UV_OFFLINE_ENV_KEY = "UV_OFFLINE"
#: Set by an evaluation that wants each failed rollout back as Gym's failure row (``_ng_failure_class`` and
#: the ``_ng_failure_*`` fields) instead of an error that fails every rollout in the batch. Off unless
#: set: GRPO shares this host, and its consumers haven't been checked against failure rows.
ROUTE_FAILURES_TO_SIDECAR_ENV_KEY = "NHX_GYM_ROUTE_FAILURES_TO_SIDECAR"
NEMO_GYM_EXTRA_ROOTS_ENV_KEY = "NEMO_GYM_EXTRA_ROOTS"
#: Writable copy of the image Gym checkout. ``gym_host.sh`` stages it here before this process starts.
IMAGE_GYM_SRC_ENV_KEY = "SANDBOXED_GYM_SRC_DIR"
DEFAULT_IMAGE_GYM_SRC = "/tmp/gym-src/Gym"
# The checkout gym_host.sh copies from. The training container can read it before that copy.
IMAGE_GYM_TREE_ENV_KEY = "SANDBOXED_GYM_TREE"
DEFAULT_IMAGE_GYM_TREE = "/opt/nemo-rl/3rdparty/Gym-workspace/Gym"
#: Which agent, resources server, and model to run. Gym has no schema for this key, so
#: the host pops it and rewrites ``config_paths`` before Gym parses the dict.
ENVIRONMENT_COMPONENT_SELECTION_CONFIG_KEY = "_nhx_environment_component_selection"
# Mirrors DEFAULT_GYM_PORT_RANGE_{LOW,HIGH} in nemo_rl.distributed.virtual_cluster.
DEFAULT_GYM_PORT_RANGE_LOW = 5000
DEFAULT_GYM_PORT_RANGE_HIGH = 5999

_DEFAULT_HTTP_PORT = 8080
_IMAGE_GYM_REVISION: str | None = None
#: The ``nemo_gym`` package directory found before the job's variables or staged wheels changed the import path.
_STARTUP_GYM_DIR: str | None = None
_READY: bool = False
_BOOTSTRAP_ERROR: dict[str, Any] | None = None
_RUN_HELPER: Any = None
_HEAD_SERVER_CONFIG: Any = None
_ROLLOUT_HELPER: Any = None
_EVENT_LOOP: asyncio.AbstractEventLoop | None = None
_EVENT_LOOP_LOCK = threading.Lock()

#: The sandbox proxy gives up on a request whose first byte has not arrived within 180s, a cap its
#: config does not expose, and a batch routinely outlasts that. Whitespace is a valid JSON prefix,
#: so writing it while the work runs costs the reader nothing and keeps every hop's timer alive.
_HEARTBEAT_INTERVAL_S = 15.0
#: With no hop left to time a rollout out, the host has to be what gives up: a wedged batch would
#: otherwise heartbeat until the sandbox's ttl_s.
ROLLOUT_DEADLINE_ENV_KEY = "NHX_ROLLOUT_DEADLINE_S"
_DEFAULT_ROLLOUT_DEADLINE_S = 30 * 60.0
# Bounded so a deeply recursive failure cannot produce an oversized error response.
_TRACEBACK_FRAMES = 20
_MAX_TRACEBACK_CHARS = 8_000


def _env_int(name: str, default: int) -> int:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    return int(raw)


def _env_float(name: str, default: float) -> float:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    return float(raw)


#: Env vars whose values are masked before a line is captured. The tail is returned to the caller
#: and stored in job logs, so anything a component prints about its own environment must not be.
_SECRET_ENV_NAME_RE = re.compile(r"KEY|TOKEN|SECRET|PASS|CREDENTIAL|AUTH|PRIVATE", re.IGNORECASE)
#: Short enough that one runaway line cannot fill the failure response on its own.
_MAX_CAPTURED_LINE_CHARS = 500
#: Below this, a value is too short to be a credential and masking it only obscures the output.
_MIN_MASKED_SECRET_CHARS = 8


class _OutputTail:
    """Keeps the last ``limit`` lines written through it, and passes them on unchanged."""

    def __init__(self, stream: Any, buffer: collections.deque[str], secrets: tuple[str, ...] = ()) -> None:
        self._stream = stream
        self._buffer = buffer
        self._secrets = secrets
        self._partial = ""
        # Past the captured width, plus the longest secret: a secret starting inside that width is
        # held whole, so masking still matches it. Anything beyond would be truncated away anyway.
        self._retain = _MAX_CAPTURED_LINE_CHARS + max((len(secret) for secret in secrets), default=0)

    def write(self, text: str) -> int:
        self.capture(text)
        return self._stream.write(text)

    def capture(self, text: str) -> None:
        """Retain bounded, scrubbed text without forwarding it to the destination."""
        # Captured only once a line terminator arrives. Masking each write on its own would store a
        # secret straddling two writes as two fragments, neither of which matches it.
        pending = self._partial + text
        self._partial = "" if pending.endswith(("\n", "\r")) else pending.rpartition("\n")[2]
        for line in pending[: len(pending) - len(self._partial)].splitlines():
            if line.strip():
                self._buffer.append(self._scrub(line))
        # A writer under no obligation to emit a newline would otherwise grow this without bound.
        self._partial = self._partial[: self._retain]

    def pending_line(self) -> str:
        """Return the bounded, scrubbed final line even when it has no terminator."""
        return self._scrub(self._partial) if self._partial.strip() else ""

    def _scrub(self, line: str) -> str:
        for secret in self._secrets:
            line = line.replace(secret, "***")
        return line[:_MAX_CAPTURED_LINE_CHARS]

    def flush(self) -> None:
        self._stream.flush()

    def __getattr__(self, name: str) -> Any:
        return getattr(self._stream, name)


_OUTPUT_TAIL_LINES = 80

#: Bounded well below the rollout deadline: preflight runs on every host start.
_PREFLIGHT_TIMEOUT_S = 20.0

_OUTPUT_TAIL: collections.deque[str] = collections.deque(maxlen=_OUTPUT_TAIL_LINES)


def secret_values(env: collections.abc.Mapping[str, str]) -> tuple[str, ...]:
    """The values in ``env`` that output masking treats as secrets: those of credential-like names.

    Shared with host providers that must mask the host's output themselves, so both use one rule.
    """
    return tuple(
        sorted(
            {
                value
                for name, value in env.items()
                if _SECRET_ENV_NAME_RE.search(name) and len(value) >= _MIN_MASKED_SECRET_CHARS
            }
        )
    )


def _captured_output_secrets() -> tuple[str, ...]:
    """Values masked out of captured output.

    The policy key is read from the config as well as the environment: it is only an ``${oc.env:}``
    reference on a platform job, and a config that inlines it literally is masked by no env name.
    """
    values = set(secret_values(os.environ))
    try:
        values.add(_resolved_policy_route(_load_global_config_dict())[1])
    except Exception:
        pass
    return tuple(value for value in values if len(value) >= _MIN_MASKED_SECRET_CHARS)


class _FdOutputTail:
    """Tee an inherited fd, not just Python writes, into the bounded diagnostic tail.

    One daemon drains each pipe throughout training, rather than waiting for an error.
    The saved destination still receives the output; no on-disk log can grow
    without bound. Captures live for this dedicated host process's lifetime.
    """

    def __init__(self, fd: int, secrets: tuple[str, ...]) -> None:
        self._lock = threading.Lock()
        self._fd = fd
        self._read_fd, write_fd = os.pipe()
        os.set_blocking(self._read_fd, False)
        self._destination = os.fdopen(os.dup(fd), "wb", buffering=0)
        self._tail: _OutputTail | None = _OutputTail(None, _OUTPUT_TAIL, secrets)
        self._decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
        os_dup2(write_fd, fd)
        os_close(write_fd)
        threading.Thread(target=self._run, daemon=True, name=f"gym-output-{fd}").start()

    def drain(self, *, max_chunks: int = 1) -> str:
        """Drain queued output, with a byte budget even if a component keeps writing."""
        with self._lock:
            for _ in range(max_chunks):
                try:
                    chunk = os_read(self._read_fd, 65536)
                except BlockingIOError:
                    break
                if not chunk:
                    break
                if self._tail is not None:
                    try:
                        self._tail.capture(self._decoder.decode(chunk))
                    except Exception:
                        # Fail closed if capture/redaction breaks. Keep pumping raw container
                        # logs, but never publish a partially scrubbed diagnostic.
                        self._tail = None
                try:
                    # Only the diagnostic copy is decoded. Container logs retain original bytes,
                    # including invalid UTF-8, and raw writes may complete only part of a chunk.
                    remaining = memoryview(chunk)
                    while remaining:
                        written = self._destination.write(remaining)
                        if not written:
                            break
                        remaining = remaining[written:]
                except (OSError, ValueError):
                    # A broken or closed container sink must not stop capture or pipe draining.
                    pass
            try:
                return self._tail.pending_line() if self._tail is not None else ""
            except Exception:
                self._tail = None
                return ""

    def _run(self) -> None:
        """Pump until process exit; a broken reader must not leave writers blocked."""
        try:
            while True:
                select([self._read_fd], [], [])
                self.drain()
        except Exception:
            # If the pipe itself fails, restore the host fd for subsequent writes. Closing the
            # reader also makes existing children fail fast rather than hang on a full pipe.
            try:
                os_dup2(self._destination.fileno(), self._fd)
            finally:
                os_close(self._read_fd)


_OUTPUT_CAPTURES: tuple[_FdOutputTail, ...] = ()


def _install_output_tail() -> None:
    global _OUTPUT_CAPTURES
    sys.stdout.flush()
    sys.stderr.flush()
    secrets = _captured_output_secrets()
    _OUTPUT_CAPTURES = tuple(_FdOutputTail(fd, secrets) for fd in (1, 2))
    # Uncaught Python tracebacks are printed before atexit, but daemon pumps are not joined.
    atexit.register(_drain_output_captures)


def _drain_output_captures() -> list[str]:
    """Forward final/error output with a bounded read budget of 1 MiB per fd."""
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.flush()
        except (OSError, ValueError):
            pass
    pending = []
    for capture in _OUTPUT_CAPTURES:
        try:
            if line := capture.drain(max_chunks=16):
                pending.append(line)
        except OSError:
            # The reader may already have restored a failed pipe's original output fd.
            pass
    return pending


def _runtime_error(code: str, message: str) -> dict[str, Any]:
    pending = _drain_output_captures()
    error: dict[str, Any] = {"code": code, "message": message}
    # Copy before iterating: component-reader threads can append while an HTTP handler renders.
    tail = (list(_OUTPUT_TAIL.copy()) + pending)[-_OUTPUT_TAIL_LINES:]
    if tail:
        error["host_output_tail"] = tail
    return {"error": error}


def resolved_spawned_entries(resolved: collections.abc.Mapping[str, Any] | None = None) -> dict[str, list[str]]:
    """Entries Gym actually started, as ``{name: [server type, ...]}``.

    NeMo-RL's coverage check asks the actor for this after spinup. The resolved
    config lives in this process, after ``RunHelper.start``, not in the actor.
    """
    if resolved is None:
        from nemo_gym.global_config import get_global_config_dict

        resolved = get_global_config_dict()
    entries: dict[str, list[str]] = {}
    for name, entry in resolved.items():
        if not isinstance(entry, collections.abc.Mapping):
            continue
        types = [
            key
            for key in _SERVER_TYPE_KEYS
            if isinstance(group := entry.get(key), collections.abc.Mapping)
            and any(isinstance(server, collections.abc.Mapping) and "entrypoint" in server for server in group.values())
        ]
        if types:
            entries[str(name)] = types
    return entries


def _load_global_config_dict() -> dict[str, Any]:
    raw = os.environ.get(GYM_GLOBAL_CONFIG_ENV_KEY, "").strip()
    if not raw:
        raise RuntimeError(f"{GYM_GLOBAL_CONFIG_ENV_KEY} is not set")
    parsed = json.loads(raw)
    if not isinstance(parsed, dict):
        raise RuntimeError(f"{GYM_GLOBAL_CONFIG_ENV_KEY} must be a JSON object")
    return parsed


class PolicyCredentialRejected(RuntimeError):
    """The policy endpoint rejected the configured credential."""


def _resolve_env_interpolation(raw: str) -> str:
    """Resolve ``${oc.env:VAR}`` and ``${oc.env:VAR,default}``, leaving anything else untouched.

    Not OmegaConf: this module is injected verbatim into the sandbox image and may import only the
    standard library, PyYAML and ``nemo_gym``.
    """

    def substitute(match: re.Match[str]) -> str:
        name, _, default = match.group(1).partition(",")
        return os.environ.get(name.strip(), default.strip())

    return re.sub(r"\$\{oc\.env:([^}]*)\}", substitute, raw)


def _first_str(value: Any) -> str:
    """Policy fields take a list as well as a scalar; a list of endpoints is probed at its first."""
    if isinstance(value, (list, tuple)):
        value = value[0] if value else ""
    return value if isinstance(value, str) else ""


def _resolved_policy_route(global_config: dict[str, Any]) -> tuple[str, str, str]:
    """Return ``(base_url, api_key, model_name)``, or empty strings if any stayed unresolved.

    Gym supports interpolation forms this resolver does not. Those are Gym's to resolve, so a value
    still holding ``${`` is reported as unresolved rather than probed as a literal.
    """
    values = tuple(
        _resolve_env_interpolation(_first_str(global_config.get(key)))
        for key in ("policy_base_url", "policy_api_key", "policy_model_name")
    )
    if any("${" in value for value in values):
        return "", "", ""
    return values


class _RefuseRedirect(urllib.request.HTTPRedirectHandler):
    """Surfaces a redirect as its own status instead of following it.

    Following one re-sends the ``Authorization`` header to whatever the endpoint names, and only
    the sandbox egress policy would stand between that and an arbitrary origin.
    """

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: D102
        return None


_NO_REDIRECT_OPENER = urllib.request.build_opener(_RefuseRedirect)


def _preflight_policy_credential(global_config: dict[str, Any]) -> None:
    """Reject a bad policy credential before Gym's servers are built."""
    base_url, api_key, model_name = _resolved_policy_route(global_config)
    if "DEEPSWE_CODEX_RUNTIME" in os.environ:
        from sandboxed_gym.runtime.deepswe_policy import probe

        work = Path(os.environ.get("NHX_WORK_PATH", "/job/work"))
        capture = model_call_capture_dir(str(work))
        if (
            global_config.get(MODEL_CALL_CAPTURE_DIR_KEY) != capture
            or global_config.get(OBSERVABILITY_ENABLED_KEY) is not True
            or global_config.get("model_call_payloads") != "none"
            or global_config.get("policy_api_key") != "${oc.env:GYM_POLICY_API_KEY}"
            or not isinstance(global_config.get("policy_base_url"), str)
            or not isinstance(global_config.get("policy_model_name"), str)
        ):
            raise ValueError("Missing DeepSWE capture or routing configuration")
        with tempfile.TemporaryFile(dir=capture):
            pass
        with (work / "startup-probe.json").open("x") as out:
            json.dump(probe(base_url, api_key, model_name, "startup"), out)
        return
    if not base_url or not api_key or not model_name:
        return

    request = urllib.request.Request(
        f"{base_url.rstrip('/')}/chat/completions",
        data=json.dumps(
            {
                "model": model_name,
                "messages": [{"role": "user", "content": "ok"}],
                "max_tokens": 1,
                "temperature": 1.0,
                "top_p": 1.0,
            }
        ).encode(),
        headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
        method="POST",
    )
    try:
        with _NO_REDIRECT_OPENER.open(request, timeout=_PREFLIGHT_TIMEOUT_S):
            return
    except urllib.error.HTTPError as error:
        # Only 401. It can mean nothing but a credential the endpoint would not accept, whereas a
        # 403 is equally an egress proxy, a per-path policy, or a quota rule -- and refusing to
        # start is unrecoverable, where letting a run proceed costs only the diagnosis.
        if error.code != 401:
            print(f"gym-host: policy preflight inconclusive (HTTP {error.code}); continuing", flush=True)
            return
        source = _policy_key_source(global_config)
        raise PolicyCredentialRejected(
            f"the policy endpoint {base_url} rejected the configured credential (HTTP 401) for model "
            f"{model_name}{source}. Every rollout would fail the same way."
        ) from error
    except Exception as error:
        print(f"gym-host: policy preflight inconclusive ({type(error).__name__}: {error}); continuing", flush=True)


def _policy_key_source(global_config: dict[str, Any]) -> str:
    raw = str(global_config.get("policy_api_key") or "")
    match = re.search(r"\$\{oc\.env:([A-Za-z_][A-Za-z0-9_]*)", raw)
    return f", read from ${match.group(1)}" if match else ""


def _free_port_in_range(low: int, high: int) -> int:
    for port in range(low, high + 1):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            try:
                sock.bind(("", port))
            except OSError:
                continue
            sock.listen(1)
            return port
    raise RuntimeError(f"no free port in range [{low}, {high}]")


def _allocate_head_server_port(global_config: dict[str, Any]) -> None:
    from nemo_gym.server_utils import HEAD_SERVER_KEY_NAME

    low = int(global_config.get("port_range_low", DEFAULT_GYM_PORT_RANGE_LOW))
    high = int(global_config.get("port_range_high", DEFAULT_GYM_PORT_RANGE_HIGH))
    port = _free_port_in_range(low, high)
    global_config[HEAD_SERVER_KEY_NAME] = {"host": "0.0.0.0", "port": port}


def model_call_capture_dir(work_path: str) -> str:
    """Absolute directory Gym writes this host's model-call captures into. Gym requires it absolute."""
    return os.path.abspath(os.path.join(work_path, MODEL_CALL_CAPTURE_SUBDIR))


def _apply_model_call_capture(global_config: dict[str, Any], work_path: str) -> None:
    """Turn Gym's per-model-call capture on, writing into a directory this host can read back.

    Set rather than defaulted: a caller's global config that leaves observability off would
    otherwise silently produce traces with no per-call timing, which is indistinguishable from a
    model that was never called.

    An unwritable work path leaves capture off instead of raising. Whether that directory can be
    created varies by sandbox provider -- the job image is why ``gym_host.sh`` stages Gym to /tmp --
    and a host that refuses to start is a far worse outcome than one whose traces lack timing.
    """
    capture_dir = model_call_capture_dir(work_path)
    try:
        os.makedirs(capture_dir, exist_ok=True)
    except OSError as error:
        print(f"gym-host: model-call capture disabled, cannot create {capture_dir}: {error}", file=sys.stderr)
        return
    global_config[OBSERVABILITY_ENABLED_KEY] = True
    global_config[MODEL_CALL_CAPTURE_DIR_KEY] = capture_dir


def _create_rollout_helper() -> Any:
    from nemo_gym.rollout_collection import RolloutCollectionHelper

    return RolloutCollectionHelper()


def _uv_cache_dir() -> str | None:
    """Cache dir uv resolves to here, or None to let Gym pick its own.

    Mirrors ``nemo_rl.environments.nemo_gym.get_nemo_gym_uv_cache_dir``, duplicated
    because this module must stay importable without ``nemo_rl``.
    """
    if not os.environ.get("NRL_CONTAINER"):
        return None
    # Prefer the explicit env var. The container image sets it, and it sidesteps
    # `uv cache dir`, which exits non-zero whenever the working directory's
    # pyproject.toml pins a [tool.uv] required-version that disagrees with the uv on
    # PATH - true in the nemo-helix image, whose WORKDIR is the platform workspace.
    configured = os.environ.get("UV_CACHE_DIR")
    if configured:
        return configured
    try:
        resolved = check_output(["uv", "cache", "dir"], text=True).strip()
    except (OSError, subprocess.SubprocessError):
        return None
    return resolved or None


def _apply_uv_dirs(global_config: dict[str, Any]) -> None:
    """Point Gym at the image-baked uv cache / venv dirs.

    The colocated path does this in ``NemoGym._spinup``, but the sandboxed path returns
    before it, so the host applies it here from the sandbox's own environment. These must
    land in the CONFIG, not just the environment: Gym overwrites ``UV_CACHE_DIR`` from the
    config key, so without it Gym falls back to ``<Gym>/cache/uv`` in the read-only image
    tree and every per-app server dies with EACCES.
    """
    cache_dir = _uv_cache_dir()
    if cache_dir:
        global_config.setdefault(UV_CACHE_DIR_KEY, cache_dir)
    venv_dir = os.environ.get("NEMO_GYM_VENV_DIR")
    if venv_dir:
        global_config.setdefault(UV_VENV_DIR_KEY, venv_dir)


def _environment_package_required() -> bool:
    """Whether the mounted environment path must be a valid FileSet package.

    The host always mounts something at ``NHX_ENVIRONMENT_PATH`` (typically ``/job/environment``).
    Image-bundled Gym has no ``nemo-environment.yaml`` there. FileSet-backed runs do, and must
    fail closed if it is missing rather than starting against the image. The orchestrator sets
    this only when serve config carried an explicit ``environment_path``.
    """
    return os.environ.get(ENVIRONMENT_PACKAGE_REQUIRED_ENV_KEY, "").strip().lower() in {"1", "true", "yes"}


def _environment_offline() -> bool:
    return os.environ.get(ENVIRONMENT_OFFLINE_ENV_KEY, "").strip().lower() in {"1", "true", "yes"}


def _reuse_image_gym_install() -> bool:
    return os.environ.get(REUSE_IMAGE_GYM_INSTALL_ENV_KEY, "").strip().lower() in {"1", "true", "yes"}


def _apply_huggingface_offline_policy() -> None:
    """Pin the Hugging Face libraries offline when the job forbids egress.

    Independent of whether a cache was staged: an offline job with no snapshot should
    fail on a missing file rather than on a blocked network. An online job is left
    alone, so a caller that set the flags deliberately keeps them.
    """
    if not _environment_offline():
        return
    os.environ["HF_HUB_OFFLINE"] = "1"
    os.environ["HF_DATASETS_OFFLINE"] = "1"


def _install_huggingface_cache_fallback(dataset_path: str, work_path: str) -> None:
    """Copy a vendored Hugging Face cache off the read-only dataset mount into writable work.

    ``datasets`` writes lock files beside the cache, so the caches cannot point at the
    mount itself.
    """
    if not dataset_path or not work_path:
        return
    source = os.path.join(dataset_path, HF_CACHE_DIRNAME)
    if not os.path.isdir(source):
        return

    destination = os.path.join(work_path, HF_CACHE_DIRNAME)
    # lexists, not exists: a dangling symlink is invisible to exists() and would survive to
    # fail copytree. Work is a writable PVC the environment also gets, so it can hold anything.
    if os.path.lexists(destination):
        if os.path.islink(destination) or not os.path.isdir(destination):
            os.unlink(destination)
        else:
            shutil.rmtree(destination)
    # symlinks=True: the hub cache links snapshots/<rev>/* at blobs/<sha>, and dereferencing
    # writes every blob twice. The links are relative, so they still land inside the copy.
    shutil.copytree(source, destination, symlinks=True)

    os.environ["HF_HOME"] = destination
    # An explicit leaf variable wins over HF_HOME, and nemo_gym claims HF_DATASETS_CACHE
    # under its own tree at import time when it is unset.
    os.environ["HF_DATASETS_CACHE"] = os.path.join(destination, "datasets")
    os.environ["HF_HUB_CACHE"] = os.path.join(destination, "hub")


def _load_runtime_environment_package(
    environment_path: str,
    *,
    required: bool,
) -> EnvironmentPackage | None:
    """Load a mounted package while preserving manifest-free bundled environments."""
    if not environment_path:
        if required:
            raise RuntimeError("a Gym environment package is required, but NHX_ENVIRONMENT_PATH is empty")
        return None

    manifest_path = os.path.join(environment_path, ENVIRONMENT_MANIFEST_FILENAME)
    if not os.path.isfile(manifest_path):
        if required:
            raise RuntimeError(f"Gym environment package is missing required manifest: {manifest_path}")
        return None

    try:
        package = load_environment_package(environment_path)
    except EnvironmentPackageError as exc:
        raise RuntimeError(f"invalid Gym environment package at {environment_path}: {exc}") from exc
    return package


def _host_stderr() -> Any:
    """The current ``sys.stderr``, looked up at call time because the host replaces it."""
    return sys.stderr


def _import_path() -> list[str]:
    """This interpreter's module search path, which the wheels-v1 install extends."""
    return sys.path


def _server_find_links(package: WheelsV1Package | AdapterWheelsV1Package) -> list[Path]:
    wheels, pool = package.wheelhouse_path, package.server_wheelhouse_path
    if pool is None:
        return [wheels]
    marker = pool / SERVER_LOCKS_MARKER
    if marker.is_file():
        excluded = {
            line.removeprefix("exclude-wheel ")
            for line in marker.read_text().splitlines()
            if line.startswith("exclude-wheel ")
        }
        if excluded:
            # uv prefers a built wheel to the sdist of the same version, even when
            # only the sdist hash matches. Keep the host's wheelhouse intact and expose
            # the other wheels through a sandbox-local view to server subprocesses.
            view = tempfile.TemporaryDirectory(prefix="gym-server-wheels-")
            atexit.register(view.cleanup)
            for wheel in package.wheel_files:
                if wheel.name not in excluded:
                    (Path(view.name) / wheel.name).symlink_to(wheel)
            wheels = Path(view.name)
    return [wheels, pool]


def _install_wheels_v1_dependencies(package: EnvironmentPackage | None, work_path: str) -> None:
    """Install a wheels-v1 environment's vendored dependencies, with no package-index access.

    Other package formats are a no-op. When the validated package is ``wheels-v1`` or
    ``adapter-wheels-v1``, every wheel under its wheelhouse is installed into the writable work
    mount, so nothing is fetched from a package index during this installation.

    Wheels land in the writable work directory. ``PYTHONPATH`` and ``sys.path`` expose them to
    Gym's children and to this process. Later server venvs stay on that wheelhouse
    (``UV_OFFLINE=1``) unless the sandbox payload already set ``UV_OFFLINE=0`` because
    ``allow_internet`` is on. ``--find-links`` alone still lets uv prefer a newer index build,
    which is why the default is offline. Hugging Face stays under ``environment_offline``.

    A failed install raises ``RuntimeError`` carrying uv's own reason, not the command line.
    """
    if not isinstance(package, (WheelsV1Package, AdapterWheelsV1Package)):
        return

    wheels_dir = str(package.wheelhouse_path)

    wheels_install_dir = os.path.join(work_path, WHEELS_V1_INSTALL_SUBDIR)
    os.makedirs(wheels_install_dir, exist_ok=True)

    # --target keeps mutable packages under the writable work mount. --only-binary closes the
    # source-distribution path opened by --find-links, including for transitive dependencies.
    # Keep uv's failure reason separately so it also reaches the exception message, even if
    # subsequent Gym output would push it out of the bounded host tail.
    result = run_process(
        [
            "uv",
            "pip",
            "install",
            "--target",
            wheels_install_dir,
            "--no-index",
            "--only-binary",
            ":all:",
            "--find-links",
            wheels_dir,
        ]
        + [str(wheel) for wheel in package.wheel_files],
        capture_output=True,
        text=True,
        check=False,
    )
    # Forwarded to the host fds so the output tail keeps it, with secrets masked.
    sys.stdout.write(result.stdout)
    _host_stderr().write(result.stderr)
    if result.returncode != 0:
        lines = [line for line in result.stderr.splitlines() if line.strip()]
        reason = "\n".join(lines[-_UV_FAILURE_REASON_LINES:]) or "uv printed no error output"
        for secret in _captured_output_secrets():
            reason = reason.replace(secret, "***")
        # The command lists every wheel, so it is left out: it would bury the reason.
        raise RuntimeError(
            f"uv pip install of {len(package.wheel_files)} wheels from {wheels_dir} "
            f"failed with exit code {result.returncode}:\n{reason}"
        )

    # Server venvs Gym builds next resolve from this wheelhouse only.
    os.environ[UV_FIND_LINKS_ENV_KEY] = ",".join(map(str, _server_find_links(package)))

    # Offline unless the payload set UV_OFFLINE=0 for allow_internet. A value already in the
    # environment wins, including an operator's own setting from the image.
    if UV_OFFLINE_ENV_KEY in os.environ:
        print(
            f"gym-host: wheels-v1 install leaving {UV_OFFLINE_ENV_KEY}={os.environ[UV_OFFLINE_ENV_KEY]} as already set",
            flush=True,
        )
    else:
        os.environ[UV_OFFLINE_ENV_KEY] = "1"

    if (pool := package.server_wheelhouse_path) is not None:
        # Gym needs a named index to select its hash-checked `uv pip install` path.
        # Offline uv can still prefer cached *index metadata* over find-links, then
        # fail to fetch an uncached remote wheel. Name only a local index in this mode;
        # UV_FIND_LINKS above supplies the flat artifact directories.
        if os.environ[UV_OFFLINE_ENV_KEY].lower() in {"1", "true"}:
            for key in UV_INDEX_ENV_KEYS:
                os.environ.pop(key, None)
            os.environ[UV_DEFAULT_INDEX_ENV_KEY] = pool.as_uri()
        elif not any(os.environ.get(key) for key in UV_INDEX_ENV_KEYS):
            os.environ[UV_DEFAULT_INDEX_ENV_KEY] = DEFAULT_PACKAGE_INDEX_URL

    # Gym starts agent and resource servers as child Python processes. Prepend the wheel target so
    # those processes can import the environment's vendored dependencies.
    existing_pythonpath = os.environ.get("PYTHONPATH")
    os.environ["PYTHONPATH"] = (
        os.pathsep.join((wheels_install_dir, existing_pythonpath)) if existing_pythonpath else wheels_install_dir
    )

    # Updating PYTHONPATH does not change the current interpreter's `sys.path`. Prepend the wheel
    # target so the host can import wheel-only packages, with the staged environment taking
    # precedence over packages baked into the runtime image.
    import_path = _import_path()
    if wheels_install_dir not in import_path:
        import_path.insert(0, wheels_install_dir)


_OPEN_SANDBOX_CONFIG = "nemo_gym/sandbox/providers/opensandbox/configs/opensandbox.yaml"


def _image_gym_tree() -> Path | None:
    """Gym checkout shipped in the training image, before the sandbox copies it writable."""
    root = Path(os.environ.get(IMAGE_GYM_TREE_ENV_KEY, DEFAULT_IMAGE_GYM_TREE))
    if (root / "nemo_gym").is_dir():
        return root
    return None


def require_packaged_nemo_gym_matches_image(environment_root: Path, image_gym_root: Path | None = None) -> bool:
    """Reject a packaged nemo-gym wheel that is not this image's Gym.

    The training container calls this before Ray starts. The sandbox host repeats it after
    copying the checkout, which is the tree Gym then imports. A package with no nemo-gym
    wheel, such as native-v1, is not a mismatch.

    Returns True when a wheel was compared. Returns False when there is nothing to compare.
    """
    root = image_gym_root if image_gym_root is not None else _image_gym_tree()
    if root is None or not (root / "nemo_gym").is_dir():
        return False
    wheelhouse = environment_root / "wheels"
    if not wheelhouse.is_dir():
        return False
    wheel = next((path for path in sorted(wheelhouse.glob("*.whl")) if _is_nemo_gym_wheel(path)), None)
    if wheel is None:
        return False
    _require_vendored_gym_matches_image(SimpleNamespace(wheel_files=(wheel,)), image_root=root)
    return True


def _require_vendored_gym_matches_image(
    package: EnvironmentPackage | None,
    image_root: Path | None = None,
) -> None:
    """Reject a nemo-gym wheel whose library is not the one in this image.

    Both can report the same version. The wheel then lands on PYTHONPATH ahead of the image
    checkout and Gym imports a mix of the two.
    """
    wheel_files = getattr(package, "wheel_files", ())
    if image_root is None:
        found = _image_gym_search_root()
        image_root = Path(found) if found else None
    library = image_root / "nemo_gym" if image_root is not None else None
    wheel = next((path for path in wheel_files if _is_nemo_gym_wheel(path)), None)
    if wheel is None or library is None or not library.is_dir():
        return

    def _mismatch() -> None:
        raise RuntimeError(
            "Gym version incompatible: the environment's nemo-gym wheel does not match the Gym "
            "in this image. Rebuild the wheelhouse from this image's Gym checkout and replace "
            "the environment fileset."
        )

    with zipfile.ZipFile(wheel) as archive:
        archived = set(archive.namelist())
        vendored = {name for name in archived if name.startswith("nemo_gym/") and name.endswith(".py")}
        # A config only the wheel carries is ignored; one the image carries must be in the wheel too.
        if _OPEN_SANDBOX_CONFIG in archived and (library.parent / _OPEN_SANDBOX_CONFIG).is_file():
            vendored.add(_OPEN_SANDBOX_CONFIG)
        if not _gym_copy_matches(library, vendored, archive.read):
            _mismatch()


def _gym_library_names(library: Path) -> set[str]:
    """A Gym library's sources and OpenSandbox config, named relative to its parent as a wheel names them."""
    names = {
        f"nemo_gym/{path.relative_to(library).as_posix()}"
        for path in library.rglob("*.py")
        if "__pycache__" not in path.parts
    }
    if (library.parent / _OPEN_SANDBOX_CONFIG).is_file():
        names.add(_OPEN_SANDBOX_CONFIG)
    return names


def _gym_copy_matches(library: Path, names: collections.abc.Set[str], read: Callable[[str], bytes]) -> bool:
    """Whether another copy of Gym, listing ``names`` and read by ``read``, is byte-identical to ``library``.

    Compares the names first, then one file at a time, and stops at the first difference.
    """
    if names != _gym_library_names(library):
        return False
    return all(read(name) == (library.parent / name).read_bytes() for name in sorted(names))


def _is_nemo_gym_wheel(path: Path) -> bool:
    """PEP 427 distribution field: the filename before the first ``-``, normalized."""
    distribution, separator, _rest = path.name.partition("-")
    return bool(separator) and distribution.replace("_", "-").lower() == "nemo-gym"


def _image_gym_search_root() -> str | None:
    """Gym checkout the host script copied out of the training image, when that copy exists."""
    root = os.environ.get(IMAGE_GYM_SRC_ENV_KEY, DEFAULT_IMAGE_GYM_SRC)
    if os.path.isdir(root):
        return os.path.realpath(root)
    return None


def _container_gym_venv() -> Path | None:
    """The virtualenv this host runs in, which carries Gym and Gym's dependency closure.

    The runtime image activates it (``VIRTUAL_ENV``); ``sys.prefix`` is the same place when the
    host was started with that interpreter directly. Check for an activatable venv here.
    The image build supplies Gym's completion marker after validating the installation.
    """
    candidate = Path(os.environ.get("VIRTUAL_ENV") or sys.prefix)
    if (candidate / "bin" / "python").exists() and (candidate / "bin" / "activate").exists():
        return candidate
    return None


def _is_writable_dir(path: Path) -> bool:
    try:
        path.mkdir(parents=True, exist_ok=True)
        return access(path, os.W_OK)
    except OSError:
        return False


def _ensure_writable_uv_dirs(global_config: dict[str, Any], work_path: str) -> None:
    """Move Gym's uv venv root and uv cache to writable places when this uid cannot write them.

    The venv root moves under ``work_path`` and the cache moves to local temp.

    The image bakes both as root, but a sandbox platform may force a non-root uid (OpenShift
    SCCs do). Gym then fails the first time it builds a component venv or touches the cache.
    A writable location is left as is. The cache stays off ``work_path`` because that mount
    may be NFS, where uv's source builds fail to remove their build directories (ENOTEMPTY).
    """
    venv_root = global_config.get(UV_VENV_DIR_KEY)
    if venv_root:
        _writable_component_venv_root(venv_root, work_path, global_config)
    # Gym reads its config; the wheels-v1 install runs uv directly and reads UV_CACHE_DIR. The two
    # can name different caches, so both must end up writable.
    configured = global_config.get(UV_CACHE_DIR_KEY)
    read_only = [d for d in (configured, os.environ.get("UV_CACHE_DIR")) if d and not _is_writable_dir(Path(d))]
    if not read_only:
        return
    cache_dir = configured if configured and configured not in read_only else None
    if cache_dir is None:
        # ponytail: the fallback starts empty, so the image's warm cache is not reused and
        # packages download again. Upgrade path: seed it from the baked cache.
        cache_dir = tempfile.mkdtemp(prefix=UV_CACHE_FALLBACK_PREFIX)
        print(f"gym-host: {', '.join(read_only)} is read-only; the uv cache lives under {cache_dir}", flush=True)
    global_config[UV_CACHE_DIR_KEY] = os.environ["UV_CACHE_DIR"] = cache_dir


def _writable_component_venv_root(configured_root: str, work_path: str, global_config: dict[str, Any]) -> Path:
    """Return a venv root this host may write under, mirroring the image's baked venvs if needed.

    ``/opt/gym_venvs`` is often read-only for the sandbox's uid. Gym reads one ``uv_venv_dir``
    for every component, so moving it would hide the image's prebuilt venvs; instead the baked
    entries are linked into the writable root so ``skip_venv_if_present`` still finds them.
    """
    root = Path(configured_root)
    if _is_writable_dir(root):
        return root

    mirrored_root = Path(work_path, COMPONENT_VENV_ROOT_SUBDIR)
    mirrored_root.mkdir(parents=True, exist_ok=True)
    if root.is_dir():
        for kind_dir in sorted(path for path in root.iterdir() if path.is_dir()):
            for server_dir in sorted(path for path in kind_dir.iterdir() if path.is_dir()):
                mirrored = mirrored_root / kind_dir.name / server_dir.name
                if mirrored.exists() or mirrored.is_symlink():
                    continue
                mirrored.parent.mkdir(parents=True, exist_ok=True)
                os.symlink(server_dir, mirrored)
    global_config[UV_VENV_DIR_KEY] = str(mirrored_root)
    print(f"gym-host: {root} is read-only; component venvs live under {mirrored_root}", flush=True)
    return mirrored_root


def _link_wheels_v1_component_venvs(
    package: EnvironmentPackage | None,
    global_config: dict[str, Any],
    work_path: str,
) -> None:
    """Give each wheels-v1 component the container's Gym install as its venv.

    The wheels-v1 contract: the runtime image provides Gym and everything Gym needs; the
    wheelhouse provides only what the package's own servers add, and this host has already
    installed those onto ``PYTHONPATH`` (see `_install_wheels_v1_dependencies`). Left alone, Gym
    would still build a fresh venv for every package server and install Gym's whole closure
    into it from a package index, which is slow, duplicates the image, and fails outright
    under a sandbox that allows no index egress.

    Gym skips that build when ``skip_venv_if_present`` is set and the component's venv has
    Python, an activation script and the setup completion marker. For every package server directory
    Gym can discover (one holding an install marker), the venv path is made a symlink to the
    container's own venv. Gym activates it and runs the entrypoint; the server's extra
    dependencies come from ``PYTHONPATH``. A venv that already exists at that path, such as an
    image-baked one for a same-named built-in, is kept.

    Only wheels-v1 opts in: native-v1 declares that its dependencies resolve from an index. The
    caller opts in too (``NHX_REUSE_IMAGE_GYM_INSTALL``): this host is shared with GRPO, whose
    documented wheels-v1 contract still vendors the full closure.
    """
    if not isinstance(package, WheelsV1Package) or not _reuse_image_gym_install():
        return
    if not global_config.get(SKIP_VENV_IF_PRESENT_KEY):
        print(
            f"gym-host: {SKIP_VENV_IF_PRESENT_KEY} is off; wheels-v1 servers will build their own venvs",
            flush=True,
        )
        return
    container_venv = _container_gym_venv()
    if container_venv is None:
        print("gym-host: no activatable container venv found; wheels-v1 servers will build their own venvs", flush=True)
        return
    server_dirs = [
        (kind, server_dir)
        for kind in _CUSTOM_SERVER_SUBDIRS
        if (package.root / kind).is_dir()
        for server_dir in sorted(path for path in (package.root / kind).iterdir() if path.is_dir())
        if any((server_dir / marker).is_file() for marker in SERVER_INSTALL_MARKERS)
    ]
    if not server_dirs:
        return

    configured_root = global_config.get(UV_VENV_DIR_KEY) or os.environ.get("NEMO_GYM_VENV_DIR")
    if not configured_root:
        # Gym's default is `<server dir>/.venv`, which is inside the read-only environment mount.
        configured_root = str(Path(work_path, COMPONENT_VENV_ROOT_SUBDIR))
        global_config[UV_VENV_DIR_KEY] = configured_root
    venv_root = _writable_component_venv_root(configured_root, work_path, global_config)

    for kind, server_dir in server_dirs:
        venv_path = venv_root / kind / server_dir.name / COMPONENT_VENV_DIRNAME
        if venv_path.exists() or venv_path.is_symlink():
            print(f"gym-host: keeping existing venv for {kind}/{server_dir.name} at {venv_path}", flush=True)
            continue
        marker = container_venv / ".nemo-gym-setup-complete"
        if not marker.is_file():
            raise RuntimeError(
                f"Cannot reuse the Gym host environment for wheels-v1 because {marker} is missing. "
                "Rebuild the host image and create the marker after validating the Gym installation."
            )
        venv_path.parent.mkdir(parents=True, exist_ok=True)
        os.symlink(container_venv, venv_path)
        print(
            f"gym-host: {kind}/{server_dir.name} uses the container's Gym install ({container_venv}); "
            "its extra dependencies come from the wheelhouse",
            flush=True,
        )


def _verify_staged_package(package: EnvironmentPackage, expected_digest: str) -> None:
    """Check the mounted package and the server source tree searched first by Gym."""
    files = environment_inventory(package.root)
    if inventory_digest(files) != expected_digest:
        raise EnvironmentPackageError("Staged environment differs from its approved SHA-256")
    root = Path(_image_gym_search_root() or package.root)
    for path, expected in files.items():
        if path.split("/", 1)[0] not in _CUSTOM_SERVER_SUBDIRS or not path.endswith(".py"):
            continue
        staged = root / path
        if not staged.is_file() or not staged.resolve().is_relative_to(root.resolve()):
            raise EnvironmentPackageError(f"Missing staged server module: {path}")
        with staged.open("rb") as stream:
            if hashlib.file_digest(stream, "sha256").hexdigest() != expected:
                raise EnvironmentPackageError(f"Staged server module differs: {path}")
        print(f"gym-host: verified {staged} sha256={expected}", flush=True)
    if "DEEPSWE_CODEX_RUNTIME" in os.environ:
        from sandboxed_gym.runtime import codex_runtime

        dest = Path(os.environ.get("NHX_WORK_PATH", "/job/work")) / "runtime"
        if os.environ["DEEPSWE_CODEX_RUNTIME"] != str(dest) or codex_runtime.ARCHIVE not in files:
            raise EnvironmentPackageError("Expected an approved runtime in the host work directory")
        codex_runtime.install(package.root / codex_runtime.ARCHIVE, dest, files[codex_runtime.ARCHIVE])
    print(f"gym-host: verified environment sha256={expected_digest}", flush=True)


def _prepare_private_model_checkout(config: dict[str, Any], package: EnvironmentPackage | None) -> None:
    """Wheel-only hosts need a writable copy of the image's model server before package staging."""
    if not config.get("_nhx_private_model"):
        return
    if package is not None and (package.root / "responses_api_models").exists():
        raise EnvironmentPackageError("A private model must come from the host image")
    if _image_gym_search_root() is not None:
        return
    model = Path("responses_api_models") / "openai_model"
    source = Path(python_install_path("purelib")) / model
    if not (source / "app.py").is_file():
        raise RuntimeError("Missing pinned Gym model")
    checkout = Path(tempfile.mkdtemp(prefix="gym-private-"))
    atexit.register(shutil.rmtree, checkout, ignore_errors=True)
    shutil.copytree(source, checkout / model)
    os.environ[IMAGE_GYM_SRC_ENV_KEY] = str(checkout)


def _install_private_model(config: dict[str, Any]) -> None:
    """Keep the model implementation in the image, outside the environment FileSet."""
    if not config.pop("_nhx_private_model", False):
        return
    root = _image_gym_search_root()
    if not root:
        raise RuntimeError("Private model requires an image checkout")
    server = Path(root) / "responses_api_models" / "openai_model"
    if not (server / "app.py").is_file() or server.is_symlink():
        raise RuntimeError("Missing pinned Gym model")
    with (server / "nhx_model.py").open("xb") as out:
        out.write(Path(__file__).with_name("private_openai_model.py").read_bytes())
    # An explicit default_host overrides Gym's per-server address selection, even on loopback.
    config.pop("default_host", None)
    config.update(use_absolute_ip=True, absolute_ip_server_types=["responses_api_models"])
    model = config.setdefault("policy_model", {}).setdefault("responses_api_models", {}).setdefault("openai_model", {})
    model.update(entrypoint="nhx_model.py", port=21001, num_workers=1)


def _stage_packaged_servers_into_gym_checkout(package: EnvironmentPackage) -> bool:
    """Copy packaged servers onto the writable Gym checkout Gym will actually launch.

    Gym starts a server with ``cd <server dir> && python app.py``. A FileSet directory wins
    that resolution when it contains ``requirements.txt``, but it sits outside the checkout, so
    ``../../pyproject.toml`` is missing and the launch looks for ``app.py`` in a directory that
    is not the tree ``gym_host.sh`` staged under ``/tmp``. Copying the shipped server onto that
    checkout, then searching the checkout first, runs the packaged ``app.py`` from the tree the
    other servers already use.

    A directory with no ``app.py`` is a reference to the image's built-in of the same name.
    Leave that built-in in place.
    """
    image_root = _image_gym_search_root()
    if image_root is None:
        return False
    image = Path(image_root)
    staged: list[str] = []
    loose_files: list[tuple[str, Path]] = []
    for kind in _CUSTOM_SERVER_SUBDIRS:
        kind_dir = package.root / kind
        if not kind_dir.is_dir():
            continue
        for entry in sorted(kind_dir.iterdir()):
            # No app.py means a reference to the image built-in. Leave it untouched.
            # A file next to a server, such as settings.json, is read via ../ from app.py.
            if not entry.is_dir():
                if entry.is_file():
                    loose_files.append((kind, entry))
                continue
            if not (entry / "app.py").is_file():
                continue
            if not any((entry / marker).is_file() for marker in SERVER_INSTALL_MARKERS):
                continue
            destination = image / kind / entry.name
            if destination.exists():
                shutil.rmtree(destination)
            destination.parent.mkdir(parents=True, exist_ok=True)
            shutil.copytree(entry, destination, symlinks=False)
            staged.append(f"{kind}/{entry.name}")
    if not staged:
        return False
    for kind, entry in loose_files:
        dest = image / kind / entry.name
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(entry, dest)
    # app.py runs from the checkout, so ../../shared/settings.json has to land there too.
    # Server trees are already copied. Wheelhouses stay on the package mount. nemo_gym is the library
    # the host imports from this checkout, so a package copy must not replace it.
    for entry in package.root.iterdir():
        if entry.name in _CUSTOM_SERVER_SUBDIRS or entry.name in {WHEELS_V1_SUBDIR, SERVER_WHEELS_SUBDIR, "nemo_gym"}:
            continue
        if entry.name == "runtime" and "DEEPSWE_CODEX_RUNTIME" in os.environ:
            continue
        dest = image / entry.name
        if entry.is_dir():
            shutil.copytree(entry, dest, symlinks=False, dirs_exist_ok=True)
        elif entry.is_file():
            shutil.copy2(entry, dest)
    print(f"gym-host: staged packaged servers onto {image}: {', '.join(staged)}", flush=True)
    return True


def _prepend_environment_search_root(environment_root: str, *, checkout_first: bool = False) -> None:
    """Search the image Gym checkout and the mounted package, then operator roots.

    Gym resolves a server directory from ``NEMO_GYM_EXTRA_ROOTS`` before the install root.
    The library wheel is first on ``PYTHONPATH``, so that install root has no server trees.
    Servers the package does not ship, such as ``simple_agent`` and ``vllm_model``, resolve
    from the image checkout. The package stays first until its servers have been copied onto
    that checkout; after that the checkout has to win, because that is the tree ``python app.py``
    can run.
    """
    existing = [root for root in os.environ.get(NEMO_GYM_EXTRA_ROOTS_ENV_KEY, "").split(os.pathsep) if root]
    image_root = _image_gym_search_root()
    if checkout_first and image_root:
        roots = [image_root, environment_root]
    else:
        roots = [environment_root]
        if image_root:
            roots.append(image_root)
    roots.extend(existing)
    deduplicated = list(dict.fromkeys(roots))
    os.environ[NEMO_GYM_EXTRA_ROOTS_ENV_KEY] = os.pathsep.join(deduplicated)


def _compose_gym_config_with_environment_package(
    global_config: dict[str, Any],
    package: EnvironmentPackage | None,
) -> dict[str, Any]:
    """Build Gym's ``config_paths`` from the mounted package plus any built-in fallbacks.

    The eval job records which agent, resources server, and model to run in a temporary
    key. Here, we remove it and turn it into a ``config_paths`` list Gym expects.

    We start with the YAML files the package itself declared. If the package does not
    include the chosen agent or resources server, we add the matching built-in YAML
    from the image. If the package already has the agent or resources server, we skip
    the built-in copy — otherwise Gym would load two of the same name.

    A package that uses the same name for both an agent and a resources server is
    rejected here, before Gym starts and hits that collision itself.
    """
    # Build the Gym-ready config on a copy, leaving the Evaluator payload unchanged.
    gym_config = dict(global_config)
    # This key is an Evaluator-to-host handoff, not part of Gym's schema. Remove it
    # before the completed dictionary is passed to Gym's config parser.
    selection = gym_config.pop(ENVIRONMENT_COMPONENT_SELECTION_CONFIG_KEY, None)
    if package is None:
        # Manifest-free image environments follow the existing path and need no
        # Evaluator selection metadata.
        if selection is not None:
            raise RuntimeError("Gym component selection was supplied without an environment package")
        return gym_config
    if selection is None:
        # Training writes config_paths itself. Eval supplies component selection.
        return gym_config
    if not isinstance(selection, dict):
        raise RuntimeError("A mounted environment package requires Gym component selection metadata")

    required_string_fields = ["agent_instance"]
    if gym_config.get("_nhx_model_free") is True:
        if "model_config" in selection:
            raise RuntimeError("A model-free Gym environment cannot select model_config")
    else:
        required_string_fields.append("model_config")
    # A self-scoring agent has neither field. If a server is selected, its instance and
    # fallback path must travel together, just as they did before selection became optional.
    if "resources_server_instance" in selection or "resources_server_config" in selection:
        required_string_fields.extend(["resources_server_instance", "resources_server_config"])
    for field in required_string_fields:
        if not isinstance(selection.get(field), str) or not selection[field]:
            raise RuntimeError(f"Gym component selection requires a non-empty {field!r}")

    # Optional image-bundled fallback, required only when the package does not
    # declare the selected agent instance.
    agent_config = selection.get("agent_config")
    if agent_config is not None and (not isinstance(agent_config, str) or not agent_config):
        raise RuntimeError("Gym component selection agent_config must be a non-empty string or null")

    # Inspect YAML without importing customer modules. This catches ambiguous names
    # before changing Gym's search path or starting any package code.
    try:
        components = inspect_environment_components(package)
        package_namespaces = inspect_environment_namespaces(package, components=components)
        validate_environment_namespaces(package_namespaces)
    except EnvironmentPackageError as exc:
        raise RuntimeError(f"Invalid Gym environment components: {exc}") from exc

    config_paths = [str(path) for path in package.config_paths]
    agent_instance = str(selection["agent_instance"])
    # A package-owned agent wins. Add the image config only when the selected
    # instance is absent from the package, avoiding duplicate Gym definitions.
    if agent_instance not in components.agents:
        if agent_config is None:
            raise RuntimeError(
                f"Environment package does not declare selected agent instance {agent_instance!r}, "
                "and no built-in agent_config fallback was supplied"
            )
        config_paths.append(agent_config)

    # When selected, the model YAML always comes from the image.
    if "model_config" in selection:
        config_paths.append(str(selection["model_config"]))
    resources_server_instance = selection.get("resources_server_instance")

    # Resources servers use the same package-first fallback rule as agents.
    if resources_server_instance is not None and resources_server_instance not in components.resources_servers:
        config_paths.append(str(selection["resources_server_config"]))

    # Preserve package-first ordering while removing a fallback already named by
    # the manifest. Gym uses the first matching config.
    gym_config["config_paths"] = list(dict.fromkeys(config_paths))

    return gym_config


def _require_no_model_server(resolved_config: collections.abc.Mapping[str, Any]) -> None:
    """Refuse a model-free run whose resolved Gym config still defines a model server.

    Gym follows ``config_paths`` inside the selected YAML, so an agent can pull in a built-in model
    config that neither the submission nor the package inspection sees.
    """
    models = sorted(
        str(name)
        for name, server in resolved_config.items()
        if isinstance(server, collections.abc.Mapping) and OPERATOR_MODEL_SUBDIR in server
    )
    if models:
        raise RuntimeError(f"model_type='none' conflicts with the model servers this Gym config starts: {models}")


def bootstrap_gym_host() -> tuple[Any, Any, Any]:
    """Start Gym's servers and return the helpers used to run rollouts.

    Wire the mounted package into ``config_paths`` and install its wheels before
    importing ``nemo_gym``. Gym reads extra search roots at import time, and child
    processes inherit ``PYTHONPATH`` from this process. Doing this work after the
    import would start the image's environment, or start the custom one without its
    dependencies.
    """
    global_config = _load_global_config_dict()
    # Apply writable uv locations before Gym creates per-component environments.
    _apply_uv_dirs(global_config)
    _apply_model_call_capture(global_config, os.environ.get("NHX_WORK_PATH", "/job/work"))
    # Before RunHelper.start() so Gym's child processes inherit the cache paths.
    _apply_huggingface_offline_policy()
    _install_huggingface_cache_fallback(
        os.environ.get("NHX_DATASET_PATH", ""),
        os.environ.get("NHX_WORK_PATH", "/job/work"),
    )
    environment_package = _load_runtime_environment_package(
        os.environ.get("NHX_ENVIRONMENT_PATH", ""),
        required=_environment_package_required(),
    )
    # Before the wheel is placed on PYTHONPATH and before Gym's config parser imports nemo_gym.
    # A stale library wheel shares the image's version string and would otherwise be mixed in.
    _require_vendored_gym_matches_image(environment_package)
    # Compose config paths before dependency installation or Gym imports can execute
    # anything from the mounted package.
    global_config = _compose_gym_config_with_environment_package(global_config, environment_package)
    expected_digest = os.environ.get("NHX_GYM_ENVIRONMENT_SHA256")
    if "DEEPSWE_CODEX_RUNTIME" in os.environ and not expected_digest:
        raise EnvironmentPackageError("Codex runtime requires an approved package")
    if expected_digest and environment_package is None:
        raise EnvironmentPackageError("An approved package was required but is missing")
    _prepare_private_model_checkout(global_config, environment_package)
    if environment_package is not None:
        # Copy shipped servers onto the writable checkout, then search that checkout first.
        # A FileSet directory that merely holds requirements.txt is not a tree Gym can launch.
        checkout_first = _stage_packaged_servers_into_gym_checkout(environment_package)
        _prepend_environment_search_root(str(environment_package.root), checkout_first=checkout_first)
        if expected_digest:
            _verify_staged_package(environment_package, expected_digest)
    elif global_config.get("_nhx_private_model"):
        _prepend_environment_search_root(str(_image_gym_search_root()))
    _install_private_model(global_config)
    # Before the wheels-v1 install, which uses the uv cache too.
    _ensure_writable_uv_dirs(global_config, os.environ.get("NHX_WORK_PATH", "/job/work"))
    _install_wheels_v1_dependencies(
        environment_package,
        os.environ.get("NHX_WORK_PATH", "/job/work"),
    )
    # After the wheelhouse is on PYTHONPATH and before Gym builds anything.
    _link_wheels_v1_component_venvs(
        environment_package,
        global_config,
        os.environ.get("NHX_WORK_PATH", "/job/work"),
    )

    model_free = global_config.pop("_nhx_model_free", False) is True
    if not model_free:
        _preflight_policy_credential(global_config)

    # Before the first Gym import, so a nemo_gym that shadows the startup installation never runs.
    _require_gym_import_matches_startup(
        _STARTUP_GYM_DIR, pinned_revision=_IMAGE_GYM_REVISION, import_path=_import_path()
    )
    # Import after the package is wired in: Gym reads extra search roots at import time.
    from nemo_gym.cli.env import RunHelper
    from nemo_gym.global_config import GlobalConfigDictParserConfig, get_global_config_dict
    from nemo_gym.server_utils import HEAD_SERVER_KEY_NAME, BaseServerConfig
    from omegaconf import DictConfig

    _allocate_head_server_port(global_config)

    parser_config = GlobalConfigDictParserConfig(
        initial_global_config_dict=DictConfig(global_config),
        skip_load_from_cli=True,
        skip_load_from_dotenv=True,
    )
    if model_free:
        # Gym caches the config it resolves here, and RunHelper starts from that same config.
        _require_no_model_server(get_global_config_dict(parser_config))
    if overrides := os.environ.get(HOST_OVERRIDES_ENV_KEY):
        # Gym generates the Ray pin during parsing and caches the result for RunHelper.
        # Its explicit uv --overrides replaces UV_OVERRIDE, so include the image pins there too.
        from nemo_gym.config.global_config import HEAD_SERVER_CONSTRAINTS_KEY_NAME

        resolved = get_global_config_dict(parser_config)
        resolved[HEAD_SERVER_CONSTRAINTS_KEY_NAME].extend(Path(overrides).read_text().splitlines())

    run_helper = RunHelper()
    run_helper.start(parser_config)
    # Gym may choose another port if the requested one is taken before bind.
    head_port = get_global_config_dict()[HEAD_SERVER_KEY_NAME]["port"]
    head_server_config = BaseServerConfig(host="127.0.0.1", port=head_port)
    rollout_helper = _create_rollout_helper()
    return run_helper, head_server_config, rollout_helper


#: Rollout identity a caller stamps onto its examples. NeMo-Gym honours a pre-supplied
#: ``_ng_task_index`` and assigns ``_ng_rollout_index`` itself per attempt.
NG_TASK_INDEX = "_ng_task_index"
NG_ROLLOUT_INDEX = "_ng_rollout_index"
#: Present past the first attempt only, and part of the capture filename when it is.
NG_ATTEMPT_INDEX = "_ng_attempt_index"
#: Identifies one entry of a request's ``examples``. Opaque, owned by the caller, never read by
#: Gym, and scoped to the request rather than durable. Gym's own indices cannot stand in for it:
#: ``_ng_task_index`` identifies a task, so a caller running several rollouts per task has no
#: per-example value in it, and overwriting it is not open either -- Gym groups reward-profile
#: metrics and builds model-call capture ids by task, as the capture id below does.
#: ``_ng_rollout_index`` would complete the pair, but Gym assigns it, so a caller cannot stamp it
#: on the way out.
SG_EXAMPLE_ID = "_sg_example_id"

_ROW_IDENTITY_KEYS = (NG_TASK_INDEX, NG_ROLLOUT_INDEX, SG_EXAMPLE_ID, "_ng_rollout_id", NG_ATTEMPT_INDEX)


def _with_row_identity(result: Any, row: Any) -> Any:
    """Carry the example's rollout identity onto the result when it is not already there.

    ``run_examples`` yields each result alongside the row that produced it, and that pairing is the
    only attribution a caller gets for free. Gym normally copies ``_ng_task_index`` through -- it is
    the one caller-supplied field on the allowlist -- but a caller that has to *assume* that is one
    Gym change away from silently misattributing every reward, and a consumer joining on position
    instead is one reordering away from the same. Restoring the identity here makes the join a
    property of this host rather than of Gym's copy rules.

    Additive: a value Gym returned is never overwritten, so a result that already carries its own
    index is untouched and existing consumers see exactly the fields they saw before. A caller that
    stamps no ``SG_EXAMPLE_ID`` gets results without one.
    """
    if not isinstance(result, dict) or not isinstance(row, dict):
        return result
    missing = {key: row[key] for key in _ROW_IDENTITY_KEYS if key in row and result.get(key) is None}
    return {**result, **missing} if missing else result


def _native_task(row: dict) -> bool:
    task_id = row.get("task_id")
    taskset = task_id.get("taskset") if isinstance(task_id, collections.abc.Mapping) else None
    if not isinstance(taskset, str) or not taskset:
        return False
    from nemo_gym.core.episode_types import is_materialized_task_row

    return is_materialized_task_row(row)


def _sidecar_class(row: dict, reply: dict) -> str:
    """Validate reported failure metadata with the image's Gym types, retaining the raw diagnostics."""
    from nemo_gym.core.episode_types import EpisodeId
    from nemo_gym.core.failure_records import EpisodeFailure
    from nemo_gym.rollouts.rollout_outcomes import RolloutFailureRecord

    reason = reply.get("failure_reason") or reply.get("_ng_failure_message") or "Agent reported a no-result failure"
    exception = reply.get("_ng_failure_type")
    failure = EpisodeFailure(
        failure_reason=str(reason)[:2000],
        terminal=bool(reply.get("_ng_failure_terminal")),
        failure_kind=reply.get("_ng_failure_kind", reply.get("failure_kind") or reply["_ng_failure_class"]),
        stage=reply.get("_ng_failure_stage"),
    )
    # Plain dispatch has no collector run ID. This validation record is never persisted.
    return RolloutFailureRecord(
        episode_id=EpisodeId(
            rollout_id=f"{row[NG_TASK_INDEX]}-{row[NG_ROLLOUT_INDEX]}", attempt=row.get(NG_ATTEMPT_INDEX, 0)
        ),
        run_id="sandbox",
        source="environment",
        delivery="delivered",
        failure=failure,
        exception_type=str(exception)[:2000] if exception else None,
        http_status=reply.get("_ng_failure_http_status"),
    ).sidecar_failure_class


def _flat_result(row: dict, reply: Any) -> dict:
    """Apply Gym's flat completion rules to plain dispatch without losing sidecar evidence.

    Gym's typed dispatcher drops the explicit metric-zero marker and HTTP response body.
    The host smoke test compares this path with run_outcomes at the pinned revision.
    """
    identity = {
        NG_TASK_INDEX: row[NG_TASK_INDEX],
        NG_ROLLOUT_INDEX: row[NG_ROLLOUT_INDEX],
        NG_ATTEMPT_INDEX: row.get(NG_ATTEMPT_INDEX, 0),
    }
    try:
        if not isinstance(reply, dict):
            raise ValueError("Agent /run must return a JSON object.")
        result = {**reply, **identity}
        # Only the dispatch row can supply a private capture ID via _with_row_identity.
        result.pop("_ng_rollout_id", None)
        for key in ("_ng_omitted", "_ng_omitted_rollout", "_ng_dispatch_drained", "_ng_unrouted_run_error"):
            result.pop(key, None)
        if "failure" in result and "episode_id" in result:
            raise ValueError(
                "Agents cannot return a collector-owned RolloutFailureRecord; use the shared failure markers."
            )
        legacy = result.get("_ng_failure_class")
        if legacy is not None:
            result["_ng_failure_class"] = _sidecar_class(row, result)
            # Plain run_examples reports a failed decode of a successful HTTP reply as an
            # agent error. Gym's validated collector keeps JSONDecodeError but changes its class.
            status = result.get("_ng_failure_http_status")
            if (
                legacy == result["_ng_failure_class"] == "agent_run_error"
                and result.get("_ng_failure_type") == "JSONDecodeError"
                and isinstance(status, int)
                and 200 <= status < 300
            ):
                result["_ng_failure_class"] = "environment_protocol_violation"
                result["_ng_failure_terminal"] = True
                result.pop("_ng_failure_counts_as_zero", None)
            elif isinstance(legacy, str) and legacy != result["_ng_failure_class"]:
                result["_ng_failure_legacy_class"] = legacy
        elif result.get("_ng_no_persist"):
            return {
                **row,
                **identity,
                "_ng_omitted": True,
                "_ng_failure_class": "skipped",
                "_ng_failure_terminal": True,
                "_ng_failure_message": str(result.get("error") or "Producer requested no result persistence")[:2000],
            }
        else:
            unscored = result.get("execute_only") is True and "reward" not in result
            reward = result.get("reward")
            if not isinstance(result.get("response"), dict) or (
                not unscored
                and (isinstance(reward, bool) or not isinstance(reward, (int, float)) or not math.isfinite(reward))
            ):
                raise ValueError(
                    "Completed results require a response object and a finite reward, unless execute_only is true."
                )
        return result
    except (ValueError, OverflowError) as error:
        return {
            **identity,
            "_ng_failure_class": "environment_protocol_violation",
            "_ng_failure_type": "InvalidRolloutResult",
            "_ng_failure_terminal": True,
            "_ng_failure_message": str(error),
        }


def _capture_filename(result: dict) -> str | None:
    """Gym's capture filename for this rollout, or None when it did not name one.

    Gym uses an explicit rollout ID or ``"{task}-{rollout}"``, suffixed ``-a{attempt}`` past the first attempt
    (``nemo_gym.rollout_correlation``). A result missing either index has no capture written for it
    either, so there is nothing to look for rather than something to search for.
    """
    task = result.get(NG_TASK_INDEX)
    rollout = result.get(NG_ROLLOUT_INDEX)
    if not isinstance(task, int) or not isinstance(rollout, int) or isinstance(task, bool) or isinstance(rollout, bool):
        return None
    rollout_id = result.get("_ng_rollout_id")
    if rollout_id is None:
        rollout_id = f"{task}-{rollout}"
    if not isinstance(rollout_id, str) or re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,229}", rollout_id) is None:
        return None
    attempt = result.get(NG_ATTEMPT_INDEX)
    suffix = f"-a{attempt}" if type(attempt) is int and 0 < attempt <= 9999 else ""
    return f"{rollout_id}{suffix}.capture.jsonl"


def _read_capture(capture_dir: str, result: dict, *, budget: int) -> tuple[list[dict], int]:
    """This rollout's captured model calls and the bytes they cost, or ``([], 0)``.

    Returns nothing rather than raising on every failure here -- a missing, unreadable, or
    oversized capture costs the trace its per-call timing, and must not cost the caller the rollout
    it is attached to.
    """
    name = _capture_filename(result)
    if name is None or budget <= 0:
        return [], 0
    path = os.path.join(capture_dir, name)
    try:
        if os.path.getsize(path) > budget:
            # Dropped whole rather than truncated: half a capture would project into a trace that
            # looks complete and silently under-reports the calls the agent actually made.
            return [], 0
        with open(path, "rb") as handle:
            data = handle.read()
        raw = data.decode("utf-8")
    except (OSError, UnicodeDecodeError):
        return [], 0
    calls = []
    for line in raw.splitlines():
        if not line.strip():
            continue
        try:
            call = json.loads(line)
        except ValueError:
            continue
        if isinstance(call, dict):
            calls.append(call)
    # Bytes, not characters: the budget is spent against a byte cap, and `len` on the decoded text
    # counts code points -- a CJK capture reports about a third of what it costs on the wire.
    return (calls, len(data)) if calls else ([], 0)


def _route_failures_to_sidecar() -> bool:
    """Whether this host was started with :data:`ROUTE_FAILURES_TO_SIDECAR_ENV_KEY` on."""
    return os.environ.get(ROUTE_FAILURES_TO_SIDECAR_ENV_KEY, "").strip().lower() in {"1", "true", "yes"}


async def _collect_rollout_results(
    examples: list[dict],
    head_server_config: Any,
    rollout_helper: Any,
    capture_dir: str | None = None,
    capture_budget: int = 0,
    route_failures_to_sidecar: bool = False,
) -> list[dict]:
    # Newer Gym exposes preprocessing separately from its low-level dispatcher.
    # It stamps the task/rollout IDs required by legacy environment adapters.
    # Published Gym 0.5.0 lacks this API, so keep its existing dispatch path.
    evidence = RolloutEvidence(examples) if os.environ.get("NHX_GYM_RECORD_ROLLOUTS") == "1" else None
    startup = None
    if "DEEPSWE_CODEX_RUNTIME" in os.environ:
        if not evidence or not examples[0].get("_ng_rollout_id") or not capture_dir:
            raise ValueError("Missing live rollout identity or capture")
        startup = json.loads((Path(os.environ.get("NHX_WORK_PATH", "/job/work")) / "startup-probe.json").read_bytes())
    preprocess = getattr(rollout_helper, "preprocess_examples", None)
    if callable(preprocess):
        # Gym numbers rollouts from 0 on every call, and each chunk of a batch is its own call, so keep the
        # index the caller stamped across the whole batch. ponytail: pairs rows by position, which holds
        # because this call leaves num_repeats and fan_out at their defaults; strict fails if that changes.
        examples = [
            {**row, NG_ROLLOUT_INDEX: example[NG_ROLLOUT_INDEX]} if example.get(NG_ROLLOUT_INDEX) is not None else row
            for example, row in zip(examples, preprocess(examples), strict=True)
        ]
    results: list[dict] = []
    remaining = capture_budget
    # Gym's own switch (in Gym 0.7.0): a failed agent `/run` resolves to a failure row rather than raising, which
    # would end every rollout still in flight and lose the batch. Passed only when on, so the call is
    # unchanged for a host that leaves it off.
    options: dict[str, Any] = {"route_failures_to_sidecar": True} if route_failures_to_sidecar else {}
    if evidence:
        options.update(evidence.options())
        if startup is not None:
            options.update(include_model_call_payloads=True, delete_model_call_capture=False)
    for task in rollout_helper.run_examples(examples=examples, head_server_config=head_server_config, **options):
        row, nemo_gym_result = await task
        # Recording already validates replies and returns typed failures with collector identity.
        if evidence:
            nemo_gym_result = normalize(row, nemo_gym_result)
            evidence.check({**evidence.identity, **nemo_gym_result})
        flat = evidence is None and route_failures_to_sidecar and not _native_task(row)
        result = _flat_result(row, nemo_gym_result) if flat else nemo_gym_result
        if not isinstance(result, dict):
            results.append(result)
            continue
        result = _with_row_identity(result, row)
        # Only host reads count against the capture budget. Never trust a producer's transport field.
        if MODEL_CALLS_RESULT_KEY in result:
            result = {key: value for key, value in result.items() if key != MODEL_CALLS_RESULT_KEY}
        if evidence:
            evidence.attach(row, result)
        if startup is not None and not result.get("_ng_omitted"):
            result["_nhx_startup_probe"] = startup
        if (
            capture_dir is not None
            and isinstance(nemo_gym_result, dict)
            and not ((flat or evidence) and result.get("_ng_omitted"))
        ):
            calls, spent = _read_capture(capture_dir, result, budget=remaining)
            if calls:
                remaining -= spent
                result = {**result, MODEL_CALLS_RESULT_KEY: calls}
        results.append(result)
    return results


def _ensure_event_loop() -> asyncio.AbstractEventLoop:
    """Return the process-wide event loop every rollout request runs on.

    One loop per process, not one per request: Gym's shared HTTP client binds to the loop that
    created it, so a per-request loop would leave the next request pointing at a closed one.
    """
    global _EVENT_LOOP
    with _EVENT_LOOP_LOCK:
        if _EVENT_LOOP is None:
            _EVENT_LOOP = asyncio.new_event_loop()
            threading.Thread(target=_EVENT_LOOP.run_forever, name="gym-host-event-loop", daemon=True).start()
        return _EVENT_LOOP


def submit_rollouts(
    examples: list[dict],
    head_server_config: Any,
    rollout_helper: Any,
    capture_dir: str | None = None,
    capture_budget: int = 0,
    route_failures_to_sidecar: bool = False,
) -> concurrent.futures.Future[list[dict]]:
    """Start ``examples`` on the shared loop and return without waiting.

    Handing back a future rather than the results is what lets the handler answer before the work
    finishes, so a long batch does not look to the proxy like an unresponsive server.
    """
    # Handler threads hand work to the one loop, so concurrent /rollouts/run calls interleave on
    # it rather than each running a loop of its own.
    return asyncio.run_coroutine_threadsafe(
        _collect_rollout_results(
            examples, head_server_config, rollout_helper, capture_dir, capture_budget, route_failures_to_sidecar
        ),
        _ensure_event_loop(),
    )


def run_rollouts_sync(
    examples: list[dict],
    head_server_config: Any,
    rollout_helper: Any,
    capture_dir: str | None = None,
    capture_budget: int = 0,
    route_failures_to_sidecar: bool = False,
) -> list[dict]:
    return submit_rollouts(
        examples, head_server_config, rollout_helper, capture_dir, capture_budget, route_failures_to_sidecar
    ).result()


def _json_bytes(value: Any) -> bytes:
    """``value`` as a UTF-8 JSON body."""
    return json.dumps(value).encode("utf-8")


def _error_bytes(code: str, message: str) -> bytes:
    """The host's error envelope as a body: ``{"error": {"code", "message", ...}}``."""
    return _json_bytes(_runtime_error(code, message))


def _route(path: str) -> str:
    """The request path without its query string, which no route uses."""
    return path.split("?", 1)[0]


def _host_ready() -> bool:
    """Whether bootstrap finished and the helpers a rollout needs are in place."""
    return _READY and _HEAD_SERVER_CONFIG is not None and _ROLLOUT_HELPER is not None


def encode_rollout_results(results: list[dict], max_response_bytes: int) -> bytes:
    """The response body for a finished batch: the results envelope, or an error envelope.

    Shared by ``/rollouts/run`` and ``/rollouts/results`` so a batch reads the same whichever way it was
    collected. Returns an error envelope rather than raising, because both callers have already committed to
    an answer by the time a batch finishes.
    """
    envelope = {
        "results": results,
        "job_id": os.environ.get("NHX_JOB_ID", ""),
        "environment_path": os.environ.get("NHX_ENVIRONMENT_PATH", ""),
        "work_path": os.environ.get("NHX_WORK_PATH", ""),
    }
    try:
        body = _json_bytes(envelope)
    except (TypeError, ValueError) as exc:
        # A Gym result is an arbitrary object, so encoding it is part of running the
        # batch and not a detail of the framing: a single value the environment left
        # unencodable would otherwise take down the whole response.
        detail = f"rollout results are not JSON-serializable: {exc}"
        print(f"gym-host: rollouts failed: {detail}", flush=True)
        return _error_bytes("internal", detail)
    if len(body) > max_response_bytes:
        return _error_bytes(
            "payload_too_large",
            f"response body {len(body)} exceeds max {max_response_bytes}; "
            f"lower sandbox.rollout_chunk_size or raise sandbox.max_response_bytes",
        )
    return body


#: The asynchronous rollout API: ``/rollouts/submit`` and ``/rollouts/results``. Advertised in ``/health`` so a
#: caller can tell an image that has it from one that would answer 404.
ASYNC_ROLLOUTS_FEATURE = "async_rollouts_v1"
#: A caller's request id becomes a dictionary key and appears in logs, so it is kept to a plain token.
_REQUEST_ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}")
#: Long enough that an idle caller asks rarely, short enough that every hop between the caller and the host
#: sees traffic well within its idle timeout.
MAX_RESULTS_WAIT_S = 60.0
MAX_PENDING_ROLLOUTS_ENV_KEY = "NHX_MAX_PENDING_ROLLOUTS"
DEFAULT_MAX_PENDING_ROLLOUTS = 256


def _examples_digest(examples: list) -> str:
    """A fingerprint of a batch's examples, to tell a resend of the same batch from a different one.

    Keys are sorted so the same examples match however the caller ordered each row's fields.
    """
    return hashlib.sha256(json.dumps(examples, sort_keys=True).encode("utf-8")).hexdigest()


def _is_id_list(value: Any) -> bool:
    return isinstance(value, list) and all(isinstance(item, str) for item in value)


def _results_body(found: dict[str, list]) -> bytes:
    """The ``/rollouts/results`` answer: ``{"results": [{"request_id", "response"}], "running", "unknown"}``.

    Each response is spliced in as the bytes already encoded for it, so a large batch is not decoded and
    encoded again on every poll.
    """
    items = b",".join(
        b'{"request_id":%s,"response":%s}' % (_json_bytes(request_id), body) for request_id, body in found["results"]
    )
    return b'{"results":[%s],"running":%s,"unknown":%s}' % (
        items,
        _json_bytes(found["running"]),
        _json_bytes(found["unknown"]),
    )


@dataclass
class _SubmittedRollout:
    #: Hash of the submitted examples: tells a resend of this batch from a different batch under the same id.
    digest: str
    future: concurrent.futures.Future[list[dict]]
    #: Monotonic start time, for the host deadline.
    started: float
    #: The encoded response, kept once built: a result is returned again until it is acknowledged, and a
    #: large batch is costly to encode.
    body: bytes | None = None


class AsyncRollouts:
    """Batches submitted under a caller's request id, held until the caller acknowledges their results.

    ``/rollouts/run`` ties a batch to one HTTP response, so a connection that drops after the host has
    started the work loses the results, and resending runs the batch a second time. Here the request id makes
    a resend harmless (the same id and body is the same batch), and a result stays on the host until the
    caller says it has it, so a dropped connection costs only another request.

    Nothing is evicted on its own: dropping an unacknowledged result would lose finished work silently.
    Instead, a submission beyond ``max_entries`` is refused, which the caller sees and can retry. Memory is
    therefore bounded by ``max_entries`` times the response size, not by the entry count alone.
    """

    def __init__(self, max_entries: int = DEFAULT_MAX_PENDING_ROLLOUTS) -> None:
        self.max_entries = max_entries
        self._entries: dict[str, _SubmittedRollout] = {}
        # A Condition, so a caller waiting for results wakes when a batch finishes rather than polling. The
        # lock is reentrant on purpose: cancelling a future while holding it runs the done-callback, which
        # takes it again.
        self._changed = threading.Condition(threading.RLock())

    def submit(
        self, request_id: str, digest: str, start: Callable[[], concurrent.futures.Future[list[dict]]]
    ) -> tuple[int, dict[str, Any]]:
        """Start the batch unless this id is already known. Returns the HTTP status and body to answer with."""
        with self._changed:
            entry = self._entries.get(request_id)
            if entry is not None:
                if entry.digest != digest:
                    return 409, _runtime_error(
                        "request_id_conflict", f"request id {request_id} was already used for a different batch"
                    )
                return 202, {"request_id": request_id, "state": "done" if entry.future.done() else "running"}
            if len(self._entries) >= self.max_entries:
                return 429, _runtime_error(
                    "too_many_pending_rollouts",
                    f"{len(self._entries)} batches are running or waiting to be acknowledged (max {self.max_entries})",
                )
            future = start()
            self._entries[request_id] = _SubmittedRollout(digest, future, time.monotonic())
        # Registered after the entry exists, so a waiter woken by it finds the entry.
        future.add_done_callback(lambda _: self._notify())
        return 202, {"request_id": request_id, "state": "running"}

    def results(
        self,
        ids: list[str],
        ack: list[str],
        wait_s: float,
        *,
        deadline_s: float,
        max_response_bytes: int,
    ) -> dict[str, list]:
        """Drop the acknowledged batches, then wait up to ``wait_s`` for any of ``ids`` to finish.

        Returns ``{"results": [(request_id, body)], "running": [...], "unknown": [...]}``. An id is unknown
        when it was never submitted, was already acknowledged, or the host restarted since. Acknowledging a
        batch that is still running abandons it: its future is cancelled.

        Every finished batch asked for is returned, each body within ``max_response_bytes``. Callers ask for one
        or a few ids at a time, so the answer as a whole is not split further.
        """
        until = time.monotonic() + wait_s
        with self._changed:
            for request_id in ack:
                entry = self._entries.pop(request_id, None)
                # Acknowledging a batch that is still running means the caller gave up on it.
                if entry is not None and not entry.future.done():
                    entry.future.cancel()
            while True:
                now = time.monotonic()
                waiting = [self._entries[i] for i in ids if i in self._entries]
                ready = [i for i in ids if i in self._entries and self._finished(self._entries[i], now, deadline_s)]
                # Nothing to wait for when every id is unknown: answering at once tells a caller whose host
                # restarted without holding a handler thread for the whole wait.
                if ready or not waiting or now >= until:
                    break
                # Wake at the earliest deadline too, so a batch that runs past it is reported on time.
                self._changed.wait(timeout=min([until] + [entry.started + deadline_s for entry in waiting]) - now)
            entries = {i: self._entries[i] for i in ready}
            running = [i for i in ids if i in self._entries and i not in entries]
            unknown = [i for i in ids if i not in self._entries]

        # Encoded after releasing the lock: a large batch takes a while to serialize, and other callers'
        # submits and polls should not wait on it.
        results = [(i, self._body(entry, deadline_s, max_response_bytes)) for i, entry in entries.items()]
        return {"results": results, "running": running, "unknown": unknown}

    def _notify(self) -> None:
        with self._changed:
            self._changed.notify_all()

    @staticmethod
    def _finished(entry: _SubmittedRollout, now: float, deadline_s: float) -> bool:
        return entry.future.done() or now - entry.started >= deadline_s

    @staticmethod
    def _body(entry: _SubmittedRollout, deadline_s: float, max_response_bytes: int) -> bytes:
        """The batch's response body, encoded the first time it is asked for and kept after that."""
        if entry.body is not None:
            return entry.body
        if not entry.future.done():
            # Only reached past the deadline (see _finished): stop the batch and report why.
            entry.future.cancel()
            detail = f"rollout exceeded the host deadline of {deadline_s:g}s and was abandoned"
            print(f"gym-host: rollouts failed: {detail}", flush=True)
            body = _error_bytes("deadline_exceeded", detail)
        elif entry.future.cancelled():
            body = _error_bytes("internal", "rollout was cancelled before it finished")
        else:
            try:
                results = entry.future.result()
            except InvalidRolloutEvidence:
                body = _error_bytes("invalid_rollout_evidence", "Collector rejected the rollout identity")
            except Exception as exc:
                # The batch itself failed: return the failure as its result, as /rollouts/run does in its body.
                detail = "".join(traceback.format_exception(exc, limit=_TRACEBACK_FRAMES))
                print(f"gym-host: rollouts failed: {detail}", flush=True)
                body = _error_bytes("internal", f"{type(exc).__name__}: {exc}\n{detail[-_MAX_TRACEBACK_CHARS:]}")
            else:
                print(
                    f"gym-host: rollouts -> {len(results)} result(s) collected "
                    f"{time.monotonic() - entry.started:.1f}s after submission",
                    flush=True,
                )
                body = encode_rollout_results(results, max_response_bytes)
        entry.body = body
        return body


_ASYNC_ROLLOUTS = AsyncRollouts()

#: Short requests whose body is always read in full, so the connection can carry the next request. The
#: long-running ``/rollouts/run`` keeps closing after each response, as callers and proxies expect.
_KEEP_ALIVE_PATHS = ("/health", "/rollouts/submit", "/rollouts/results")


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    _chunked: bool = False
    max_request_bytes: int = 268_435_456
    max_response_bytes: int = 268_435_456
    heartbeat_interval_s: float = _HEARTBEAT_INTERVAL_S
    rollout_deadline_s: float = _DEFAULT_ROLLOUT_DEADLINE_S
    #: Socket timeout per read or write. Bounds how long an idle kept-alive connection holds a handler
    #: thread; a waiting results call is not idle, because the handler is not reading while it waits.
    timeout = 600

    def parse_request(self) -> bool:
        parsed = super().parse_request()
        # A request line too malformed to parse leaves no path, and the parent has already chosen to close.
        if parsed and not _route(self.path).startswith(_KEEP_ALIVE_PATHS):
            self.close_connection = True
        return parsed

    def do_GET(self) -> None:
        if self.headers.get("Content-Length", "0") != "0" or self.headers.get("Transfer-Encoding"):
            # A GET body is never read, so it would be parsed as the next request on a kept-alive connection.
            self.close_connection = True
        path = _route(self.path)
        if path == "/entries":
            if _BOOTSTRAP_ERROR is not None:
                self._send_json(503, {"status": "failed", **_BOOTSTRAP_ERROR})
            elif not _READY:
                self._send_json(503, {"status": "starting"})
            else:
                self._send_json(200, {"entries": resolved_spawned_entries()})
            return
        if not path.startswith("/health"):
            self._send_empty(404)
            return
        # Must match do_POST: a host that passes /health and then 503s every rollout is
        # invisible to wait_ready.
        if _BOOTSTRAP_ERROR is not None:
            self._send_json(503, {"status": "failed", **_BOOTSTRAP_ERROR})
        elif not _host_ready():
            self._send_json(503, {"status": "starting"})
        else:
            features = [AGENT_BUNDLE_FEATURE, ASYNC_ROLLOUTS_FEATURE]
            if os.environ.get("NHX_GYM_RECORD_ROLLOUTS") == "1":
                features.append("rollout_recording_v1")
            health: dict[str, Any] = {"status": "ready", "features": features}
            if _IMAGE_GYM_REVISION:
                health["gym_revision"] = _IMAGE_GYM_REVISION
            self._send_json(200, health)

    def do_POST(self) -> None:
        path = _route(self.path)
        if path == "/rollouts/submit":
            self._submit()
            return
        if path == "/rollouts/results":
            self._results()
            return
        if not self.path.startswith("/rollouts/run"):
            # The body is left unread, so the connection cannot carry another request.
            self.close_connection = True
            self._send_empty(404)
            return
        if not _host_ready():
            self._send_json(503, _BOOTSTRAP_ERROR or _runtime_error("bootstrap_failed", "Gym host not ready"))
            return

        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            self._send_json(400, _runtime_error("internal", "invalid Content-Length header"))
            return
        if length > self.max_request_bytes:
            self._send_json(
                413,
                _runtime_error(
                    "payload_too_large",
                    f"request body {length} exceeds max {self.max_request_bytes}",
                ),
            )
            return

        raw = self.rfile.read(length)
        try:
            request = json.loads(raw.decode("utf-8") or "{}")
        except json.JSONDecodeError:
            self._send_json(
                400,
                _runtime_error("internal", "invalid JSON body"),
            )
            return

        examples = request.get("examples")
        if not isinstance(examples, list):
            self._send_json(
                400,
                _runtime_error("internal", "examples must be a list"),
            )
            return

        # The only progress signal this process emits: log_message is silenced below, and both Gym
        # servers filter their own 200s.
        print(f"gym-host: rollouts/run <- {len(examples)} example(s)", flush=True)
        started = time.monotonic()
        future = submit_rollouts(
            examples,
            _HEAD_SERVER_CONFIG,
            _ROLLOUT_HELPER,
            capture_dir=model_call_capture_dir(os.environ.get("NHX_WORK_PATH", "/job/work")),
            # Captures share the response with the rollouts they annotate, and a response over
            # the cap is refused whole -- so an unbudgeted capture would turn "traces too big"
            # into "every result lost". Half leaves the records themselves the same room they
            # have today; past it, captures stop and rollouts still return.
            capture_budget=self.max_response_bytes // 2,
            route_failures_to_sidecar=_route_failures_to_sidecar(),
        )

        # Committed to 200 before the work is done, so the first byte leaves immediately and no hop
        # can mistake a long batch for a dead one. Everything judgeable from the request alone was
        # rejected with a real status above; failures from here travel in the body as
        # {"error": ...}, which the caller already treats as fatal.
        self._chunked = self.request_version >= "HTTP/1.1"
        if not self._chunked:
            self._send_body(200, self._await_results(future, started))
            return

        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Transfer-Encoding", "chunked")
        self._announce_close()
        self.end_headers()
        try:
            body = self._await_results(future, started)
        except OSError:
            raise
        except BaseException as exc:  # noqa: BLE001
            # Headers are already sent. An exception here must still become an error body,
            # or the proxy forwards a 200 with no payload. Stdout is what the job can see.
            detail = traceback.format_exc(limit=_TRACEBACK_FRAMES)
            print(f"gym-host: rollouts/run crashed: {detail}", flush=True)
            body = self._error_body(
                "internal",
                f"{type(exc).__name__}: {exc}\n{detail[-_MAX_TRACEBACK_CHARS:]}",
            )
        if not body:
            # A zero-length chunk is the terminator, so an empty body cannot be sent as
            # one: it would reach the caller as a successful batch of nothing.
            body = self._error_body("internal", "rollout produced an empty response body")
        self._write_chunk(body)
        # Terminator. Only this ends the body.
        self.wfile.write(b"0\r\n\r\n")
        self.wfile.flush()

    def _await_results(self, future: concurrent.futures.Future[list[dict]], started: float) -> bytes:
        """Wait for ``future``, heartbeating while it runs, and return the body to send.

        Returns an error envelope rather than raising: the status line is already on the wire by
        the time this is called, so a failure can only be reported in the body.
        """
        deadline = started + self.rollout_deadline_s
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                future.cancel()
                detail = f"rollout exceeded the host deadline of {self.rollout_deadline_s:g}s and was abandoned"
                print(f"gym-host: rollouts/run failed: {detail}", flush=True)
                return self._error_body("deadline_exceeded", detail)

            # wait() rather than result(timeout=...): a rollout is free to raise TimeoutError of
            # its own, which is not this loop's tick.
            done, _ = concurrent.futures.wait([future], timeout=min(self.heartbeat_interval_s, remaining))
            if not done:
                if not self._chunked:
                    continue
                try:
                    self._write_chunk(b" ")
                except OSError as exc:
                    # The caller is gone. Nothing will read this batch, so stop paying for it:
                    # cancelling the future propagates to the collector task on the shared loop.
                    # Rollouts Gym has already started keep running until they finish -- they are
                    # its tasks, not ours, and the deadline above is what bounds them.
                    future.cancel()
                    print(
                        f"gym-host: rollouts/run abandoned, the caller disconnected: {exc}",
                        flush=True,
                    )
                    raise
                continue

            try:
                results = future.result()
            except InvalidRolloutEvidence:
                return self._error_body("invalid_rollout_evidence", "Collector rejected the rollout identity")
            except Exception as exc:
                # Returned to the caller: this process's stdout never reaches the job.
                detail = traceback.format_exc(limit=_TRACEBACK_FRAMES)
                print(f"gym-host: rollouts/run failed: {detail}", flush=True)
                return self._error_body("internal", f"{type(exc).__name__}: {exc}\n{detail[-_MAX_TRACEBACK_CHARS:]}")
            break

        print(
            f"gym-host: rollouts/run -> {len(results)} result(s) in {time.monotonic() - started:.1f}s",
            flush=True,
        )
        return encode_rollout_results(results, self.max_response_bytes)

    def _read_json_body(self) -> dict[str, Any] | None:
        """Read the request body as a JSON object, or answer the error and return None.

        On an error the body may be left unread, so the connection is closed rather than reused.
        """
        if self.headers.get("Transfer-Encoding"):
            # Only Content-Length bodies are read here; a chunked body left on the connection would be parsed
            # as the next request.
            self.close_connection = True
            self._send_json(411, _runtime_error("internal", "send the body with a Content-Length"))
            return None
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            length = -1
        if length < 0:
            # A negative length would make the read below wait for the connection to close.
            self.close_connection = True
            self._send_json(400, _runtime_error("internal", "invalid Content-Length header"))
            return None
        if length > self.max_request_bytes:
            self.close_connection = True
            self._send_json(
                413, _runtime_error("payload_too_large", f"request body {length} exceeds max {self.max_request_bytes}")
            )
            return None
        raw = self.rfile.read(length)
        try:
            request = json.loads(raw.decode("utf-8") or "{}")
        except (UnicodeDecodeError, json.JSONDecodeError):
            self._send_json(400, _runtime_error("internal", "invalid JSON body"))
            return None
        if not isinstance(request, dict):
            self._send_json(400, _runtime_error("internal", "the body must be a JSON object"))
            return None
        return request

    def _submit(self) -> None:
        """``POST /rollouts/submit``: start a batch under the caller's request id and answer at once."""
        if not _host_ready():
            # Answered before reading the body, so the connection cannot be reused.
            self.close_connection = True
            self._send_json(503, _BOOTSTRAP_ERROR or _runtime_error("bootstrap_failed", "Gym host not ready"))
            return
        request = self._read_json_body()
        if request is None:
            return
        request_id = request.get("request_id")
        examples = request.get("examples")
        if not isinstance(request_id, str) or not _REQUEST_ID_RE.fullmatch(request_id):
            self._send_json(
                400, _runtime_error("internal", "request_id must be 1-128 letters, digits, '.', '_' or '-'")
            )
            return
        if not isinstance(examples, list):
            self._send_json(400, _runtime_error("internal", "examples must be a list"))
            return

        # Called by the registry only when this id is new, so a resend never starts a second batch.
        def start() -> concurrent.futures.Future[list[dict]]:
            print(f"gym-host: rollouts/submit {request_id} <- {len(examples)} example(s)", flush=True)
            return submit_rollouts(
                examples,
                _HEAD_SERVER_CONFIG,
                _ROLLOUT_HELPER,
                capture_dir=model_call_capture_dir(os.environ.get("NHX_WORK_PATH", "/job/work")),
                # As for /rollouts/run: captures may use half the response, so traces that grow too large
                # stop being captured instead of making the whole result too large to return.
                capture_budget=self.max_response_bytes // 2,
                route_failures_to_sidecar=_route_failures_to_sidecar(),
            )

        status, payload = _ASYNC_ROLLOUTS.submit(request_id, _examples_digest(examples), start)
        self._send_json(status, payload)

    def _results(self) -> None:
        """``POST /rollouts/results``: acknowledge results, then wait briefly for any of the requested ids.

        A POST rather than a GET because it carries the acknowledgements, and acknowledging twice is harmless,
        so the caller can resend it after a dropped connection.
        """
        request = self._read_json_body()
        if request is None:
            return
        ids, ack, wait_s = request.get("ids", []), request.get("ack", []), request.get("wait_s", 0)
        if not (_is_id_list(ids) and _is_id_list(ack)):
            self._send_json(400, _runtime_error("internal", "ids and ack must be lists of request ids"))
            return
        # bool is an int to Python, and NaN or infinity would never end the wait.
        if not isinstance(wait_s, (int, float)) or isinstance(wait_s, bool) or not 0 <= wait_s < math.inf:
            self._send_json(400, _runtime_error("internal", "wait_s must be a number of seconds >= 0"))
            return
        found = _ASYNC_ROLLOUTS.results(
            ids,
            ack,
            min(float(wait_s), MAX_RESULTS_WAIT_S),
            deadline_s=self.rollout_deadline_s,
            max_response_bytes=self.max_response_bytes,
        )
        self._send_body(200, _results_body(found))

    def _error_body(self, code: str, message: str) -> bytes:
        return _error_bytes(code, message)

    def _write_chunk(self, data: bytes) -> None:
        if not data:
            return
        self.wfile.write(b"%X\r\n%s\r\n" % (len(data), data))
        self.wfile.flush()

    def _announce_close(self) -> None:
        if self.close_connection:
            self.send_header("Connection", "close")

    def _send_empty(self, status: int) -> None:
        self.send_response(status)
        self._announce_close()
        self.send_header("Content-Length", "0")
        self.end_headers()

    def _send_body(self, status: int, body: bytes) -> None:
        self.send_response(status)
        self._announce_close()
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _send_json(self, status: int, payload: dict[str, Any]) -> None:
        self._send_body(status, json.dumps(payload).encode("utf-8"))

    def log_message(self, format: str, *args: Any) -> None:
        return


class _Server(ThreadingHTTPServer):
    """``ThreadingHTTPServer`` that reports handler failures where they can be read.

    The base class prints them to stderr, which is not surfaced to the job: a request
    that died mid-response left no trace anywhere, on either side of the connection.
    """

    def __init__(self, server_address: tuple[str, int], handler: type[BaseHTTPRequestHandler]) -> None:
        self.address_family = socket.AF_INET6 if ":" in server_address[0] else socket.AF_INET
        super().__init__(server_address, handler)

    def server_bind(self) -> None:
        if self.address_family == socket.AF_INET6:
            # This file is injected into job sandboxes; keep socket setup
            # self-contained instead of relying on platform runner imports.
            self.socket.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 0)
        super().server_bind()

    def handle_error(self, request: Any, client_address: Any) -> None:
        print(
            f"gym-host: unhandled error serving {client_address}: {traceback.format_exc()}",
            flush=True,
        )


def _apply_job_env(
    raw: str | None,
    environ: collections.abc.MutableMapping[str, str] = os.environ,
    import_path: list[str] = sys.path,
) -> None:
    """Merge the job's variables, as carried in ``JOB_ENV_ENV_KEY``, into this process's environment.

    Called after the container-engine setup and privilege drop, so the job's values reach Gym and the
    servers it starts but nothing that ran before. They override the image's own variables, as they did
    when they were the container's environment; the orchestrator already left out any name it sets itself.
    The host starts isolated (``python -I``), so a job's ``PYTHONPATH`` reaches its import path here, where
    the interpreter would have put it at startup.
    """
    if not raw:
        return
    job_env = decode_job_env(raw)
    environ.update(job_env)
    if job_env.get("PYTHONPATH"):
        import_path[0:0] = [entry for entry in job_env["PYTHONPATH"].split(os.pathsep) if entry]


def _gym_package_dir(import_path: list[str]) -> str | None:
    """The directory ``import nemo_gym`` would search for submodules on ``import_path``, without running it.

    The directory, not ``__init__.py``: a symlinked ``__init__.py`` resolves to the pinned file while Python
    still imports submodules from beside the link. None unless ``nemo_gym`` is a regular package.
    """
    importlib.invalidate_caches()  # A wheel install may have just populated a directory on the path.
    try:
        spec = importlib.machinery.PathFinder.find_spec("nemo_gym", import_path)
    except (ImportError, ValueError):
        return None
    if spec is None or spec.origin is None or not spec.submodule_search_locations:
        return None
    return os.path.realpath(spec.submodule_search_locations[0])


def _require_gym_import_matches_startup(
    startup_dir: str | None, *, pinned_revision: str | None, import_path: list[str]
) -> None:
    """Reject a ``nemo_gym`` that is not the installation this host found at startup.

    The job's ``PYTHONPATH`` and staged wheels are prepended to the import path after startup. Either may
    carry its own ``nemo_gym``, which would run while ``/health`` reports the pinned revision. A copy that
    is byte-identical to the startup installation, such as a vendored wheel built from it, is accepted.
    """
    if startup_dir is None:
        if pinned_revision is not None:
            raise RuntimeError(
                f"Gym version incompatible: this host reports Gym {pinned_revision} but could not locate "
                "its nemo_gym installation at startup."
            )
        return
    package_dir = _gym_package_dir(import_path)
    if package_dir == startup_dir:
        return
    if package_dir is not None:
        candidate = Path(package_dir)
        if _gym_copy_matches(
            Path(startup_dir), _gym_library_names(candidate), lambda name: (candidate.parent / name).read_bytes()
        ):
            print(f"gym-host: nemo_gym resolves to {package_dir}, identical to the installation at startup", flush=True)
            return
    raise RuntimeError(
        f"Gym version incompatible: nemo_gym resolves to {package_dir or 'no package directory'}, not the "
        f"installation at {startup_dir}. Remove nemo_gym from the job's PYTHONPATH and the environment's wheels, "
        "or rebuild them from this image's Gym."
    )


def image_gym_revision() -> str | None:
    """Read PEP 610 provenance before applying the job environment or staging custom wheels."""
    from importlib.metadata import PackageNotFoundError, distribution

    try:
        provenance = distribution("nemo-gym").read_text("direct_url.json")
    except PackageNotFoundError:
        return None
    vcs = json.loads(provenance or "{}").get("vcs_info", {})
    return vcs.get("commit_id") if vcs.get("vcs") == "git" else None


def main() -> None:
    global _READY, _BOOTSTRAP_ERROR, _RUN_HELPER, _HEAD_SERVER_CONFIG, _ROLLOUT_HELPER
    global _IMAGE_GYM_REVISION, _STARTUP_GYM_DIR

    _IMAGE_GYM_REVISION = image_gym_revision()
    _STARTUP_GYM_DIR = _gym_package_dir(_import_path())

    # execd's token reaches this process as the sandbox's own environment. Drop it before starting anything,
    # so neither the container engine nor a Gym server inherits it: environment code that held it could run
    # commands through execd, which keeps root after this process becomes the unprivileged container user.
    os.environ.pop(EXECD_ACCESS_TOKEN_ENV, None)
    # The job's variables, held aside so the privileged setup and the services it starts never see them.
    job_env = os.environ.pop(JOB_ENV_ENV_KEY, None)
    # The agent bundle's CLI, checked only once privileges are dropped: run before the setup, it would have
    # root and SYS_ADMIN on the Docker-enabled image. Popped, so the Gym servers don't see the name.
    agent_executable = os.environ.pop(AGENT_EXECUTABLE_ENV_KEY, None)

    # Before any thread starts: dropping the capability bounding set and setting no_new_privs apply to the
    # calling thread only, so a thread started earlier would keep them. A failure is reported below, once the
    # output is captured; the job's variables are applied only when the setup succeeded.
    setup_error: Exception | None = None
    try:
        prepare_container_engine()
        activate_agent_executable(agent_executable)
        _apply_job_env(job_env, import_path=_import_path())
    except Exception as exc:
        setup_error = exc

    # After the job's variables are applied, so the secrets among them are masked in what is captured.
    # Before bootstrap, so both host output and inherited component fd 1/2 are captured.
    # Do not enable Gym's `nemo_gym_log_dir`: in nemo-gym 0.5.0 it runs each component under
    # `set -o pipefail`, which kills any non-editable install whose requirements.txt has nothing
    # left after Gym filters out its `../..` lines -- a FileSet server then dies printing nothing.
    _install_output_tail()
    Handler.max_request_bytes = _env_int("NHX_MAX_REQUEST_BYTES", Handler.max_request_bytes)
    Handler.max_response_bytes = _env_int("NHX_MAX_RESPONSE_BYTES", Handler.max_response_bytes)
    # Set from the caller's rollout_timeout_s. This, not that timeout, is what actually bounds a
    # batch: the client's is a per-read socket timeout, and the heartbeat keeps resetting it.
    Handler.rollout_deadline_s = _env_float(ROLLOUT_DEADLINE_ENV_KEY, Handler.rollout_deadline_s)
    _ASYNC_ROLLOUTS.max_entries = _env_int(MAX_PENDING_ROLLOUTS_ENV_KEY, _ASYNC_ROLLOUTS.max_entries)

    _ensure_event_loop()
    try:
        if setup_error is not None:
            raise setup_error
        _RUN_HELPER, _HEAD_SERVER_CONFIG, _ROLLOUT_HELPER = bootstrap_gym_host()
    except Exception as exc:
        # Serve anyway. Exiting takes the sandbox down with its logs, and leaves the caller
        # polling an address that never answers until its readiness timeout expires.
        traceback.print_exc()
        _BOOTSTRAP_ERROR = _runtime_error("bootstrap_failed", f"{type(exc).__name__}: {exc}")
    else:
        _READY = True

    port = _env_int("NHX_RUNTIME_HTTP_PORT", _DEFAULT_HTTP_PORT)
    # Threaded so chunked rollouts overlap and /health stays answerable mid-batch.
    # The host trusts sandbox ingress. Do not add a native IPv6 ingress path
    # just because the node supports it; the sandbox operator must opt in.
    host = os.environ.get("NHX_RUNTIME_HTTP_HOST", "0.0.0.0")
    _Server((host, port), Handler).serve_forever()


if __name__ == "__main__":
    main()
