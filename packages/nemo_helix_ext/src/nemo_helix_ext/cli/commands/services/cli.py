# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

import contextlib
import logging
import os
import subprocess
from datetime import datetime, timezone
from importlib.util import find_spec
from os import getpgid
from pathlib import Path
from time import monotonic, sleep
from typing import Annotated, NoReturn

import httpx
import psutil
import typer
from httpx import get as http_get
from nemo_helix_ext.cli.core.help_formatter import create_typer_app
from nemo_helix_ext.cli.docker_preflight import require_docker_for_default_local
from nemo_helix_ext.local.install import services_extra_install_command
from nemo_helix_ext.local.process import (
    _SIGKILL_WAIT_TIMEOUT,
    ForegroundInstanceError,
    InstanceAlreadyRunningError,
    InstanceDescriptor,
    InstanceInfo,
    InstanceStillRunningError,
    PortConflict,
    _signal_saved_process_group,
    acquire_lock,
    check_port_available_for_start,
    compute_scope,
    format_port_conflict,
    instance_log_bytes,
    is_instance_alive,
    list_instances,
    log_path_for,
    prune_instances,
    read_descriptor,
    remove_descriptor,
    remove_instance,
    start_background,
    stop_instance,
    write_descriptor,
)
from nemo_helix_plugin.client.tls import client_verify_from_env
from nhx.platform_runner.config import (
    DEFAULT_LOCAL_SERVICES_BIND_HOST,
    DEFAULT_UVICORN_KEEP_ALIVE_TIMEOUT_SECONDS,
    HelixAppConfig,
)
from nhx.platform_runner.tls import check_listener_tls
from psutil import Process

logger = logging.getLogger(__name__)

services_app = create_typer_app(name="services", help="Run Helix services locally.")

_HEALTH_TIMEOUT_SECONDS = 240
_HEALTH_POLL_INTERVAL = 2.0
_HEALTH_REQUEST_TIMEOUT = 2.0
# Leave this much of the budget after a poll sleep so the next /status probe
# still starts before the deadline. The last slice is slept, then probed once,
# so a platform that becomes ready in that slice is not torn down.
_HEALTH_TAIL_SLICE = 0.05
# Post-deadline confirmation. Long enough for a local /status, short enough
# that a 1s --ready-timeout cannot grow by a full status-request timeout.
_HEALTH_TAIL_PROBE_TIMEOUT = 0.5
_DEFAULT_PORT = 8080
_DEFAULT_STOP_TIMEOUT = 30.0


@services_app.callback(invoke_without_command=True)
def services_callback(ctx: typer.Context) -> None:
    if ctx.invoked_subcommand is None:
        typer.echo(ctx.get_help())
        base_dir_str = _effective_base_dir()
        base_dir = Path(base_dir_str) if base_dir_str else None
        running = [i for i in list_instances(base_dir=base_dir) if i.alive and i.descriptor]
        for info in running:
            desc = info.descriptor
            assert desc is not None
            typer.echo(f"\nRunning: {info.scope} (pid {desc.pid}, {desc.config.host}:{desc.config.port}, {desc.mode})")


def _require_services_extra() -> None:
    """Ensure the ``[all]`` extra (e.g. ``pyleak``) is installed."""
    if find_spec("pyleak") is not None:
        return
    typer.echo(
        "Running local Helix services needs extra components that aren't installed yet.\n"
        "\n"
        "Install them with:\n"
        f"  {services_extra_install_command()}\n",
        err=True,
    )
    raise typer.Exit(1)


def _parse_csv_option(value: str | None) -> list[str] | None:
    """Parse a comma-separated CLI option into a list."""
    if value is None:
        return None
    if value == "":
        return []
    return [item for item in value.split(",") if item]


_TlsCertFile = Annotated[
    str | None,
    typer.Option(
        "--tls-cert-file",
        help="PEM certificate (chain) to serve HTTPS with. Needs --tls-key-file; the port then serves only HTTPS.",
    ),
]
_TlsKeyFile = Annotated[
    str | None,
    typer.Option("--tls-key-file", help="Unencrypted PEM private key for --tls-cert-file."),
]


def _build_app_config(**fields: object) -> HelixAppConfig:
    """Build the platform config and check the TLS files now, so a bad value is a usage error, not a late crash."""
    try:
        platform_config = HelixAppConfig(**fields)  # ty: ignore[invalid-argument-type]
        if platform_config.tls is not None:
            check_listener_tls(platform_config.tls)
    except ValueError as error:
        raise typer.BadParameter(str(error)) from None
    return platform_config


def _child_exited(proc: subprocess.Popen[bytes] | None) -> bool:
    """True when a watched launcher has already exited."""
    return proc is not None and proc.poll() is not None


def _status_is_ready(url: str, timeout: float) -> bool:
    """True when ``/status`` returns HTTP 200 within ``timeout`` seconds."""
    # A private CA is trusted through NHX_CLIENT_SSL_CERT_FILE, as for every other Helix client.
    options = {"verify": client_verify_from_env()} if url.startswith("https:") else {}
    try:
        response = http_get(url, timeout=timeout, **options)
    except httpx.RequestError:
        return False
    return response.status_code == 200


def _wait_for_healthy(
    host: str,
    port: int,
    timeout: float = _HEALTH_TIMEOUT_SECONDS,
    poll_interval: float = _HEALTH_POLL_INTERVAL,
    proc: subprocess.Popen[bytes] | None = None,
    *,
    tls: bool = False,
) -> bool:
    """Poll ``/status`` until HTTP 200, the child exits, or the budget is spent.

    Each status request is capped to the time still left in ``timeout``. Poll
    sleeps stop short of the deadline so the next request still runs, and the
    final slice is checked once more before reporting failure.
    """
    effective_host = "localhost" if host in ("0.0.0.0", "::") else host  # noqa: S104
    url = str(httpx.URL(scheme="https" if tls else "http", host=effective_host, port=port, path="/status"))
    deadline = monotonic() + timeout
    while True:
        if _child_exited(proc):
            return False
        remaining = deadline - monotonic()
        if remaining <= 0:
            return False
        if _status_is_ready(url, min(_HEALTH_REQUEST_TIMEOUT, remaining)):
            return True
        if _child_exited(proc):
            return False
        remaining = deadline - monotonic()
        if remaining <= 0:
            return False
        sleep_for = min(poll_interval, remaining - _HEALTH_TAIL_SLICE)
        # A gap shorter than the tail slice cannot be split without a float
        # spin. Spend the rest of the budget, then probe once more.
        if sleep_for < _HEALTH_TAIL_SLICE:
            return _ready_in_tail(url, proc, remaining)
        sleep(sleep_for)


def _ready_in_tail(url: str, proc: subprocess.Popen[bytes] | None, remaining: float) -> bool:
    """Use the last slice of the budget, then probe once more.

    The follow-up is long enough for a local ``/status`` and capped so a short
    ``--ready-timeout`` cannot grow by a full status-request timeout.
    """
    sleep(remaining)
    if _child_exited(proc):
        return False
    return _status_is_ready(url, _HEALTH_TAIL_PROBE_TIMEOUT)


def _warn_bind_all(host: str) -> None:
    if host in ("0.0.0.0", "::"):  # noqa: S104
        typer.echo(
            f"Warning: binding to {host} makes the service reachable on all network interfaces.",
            err=True,
        )


def _effective_base_dir() -> str | None:
    """Allow test/internal override of the base state dir via env var."""
    return os.environ.get("_NHX_STATE_DIR")


def _find_sole_running_scope(base_dir: Path | None) -> str:
    """Return the only running scope for this working directory, or the default scope."""
    prefix = compute_scope(port=0).rsplit("-", 1)[0]
    running = [i for i in list_instances(base_dir=base_dir) if i.alive and i.scope.startswith(prefix + "-")]
    if len(running) == 1:
        return running[0].scope
    return compute_scope(port=_DEFAULT_PORT)


def _process_still_alive(proc: subprocess.Popen[bytes], scope: str, base_dir: Path | None) -> bool:
    """True when the child process or its instance lock is still held."""
    process_running = proc.poll() is None
    instance_alive = is_instance_alive(scope, base_dir=base_dir)
    return process_running or instance_alive


def _saved_process_group(proc: subprocess.Popen[bytes]) -> tuple[int, float] | None:
    """Return the launcher's process group and create time while it still exists.

    Both values are captured together so a later signal can tell this group from
    a recycled pid. ``ProcessLookupError`` means the pid is already gone.
    """
    try:
        pgid = getpgid(proc.pid)
        created = Process(proc.pid).create_time()
    except (ProcessLookupError, psutil.Error):
        return None
    except OSError:
        logger.debug("Failed to read process group for pid %s", proc.pid, exc_info=True)
        return None
    return pgid, created


def _release_stuck_instance(
    proc: subprocess.Popen[bytes],
    *,
    scope: str,
    base_dir: Path | None,
    group: tuple[int, float] | None,
    launcher_exited: bool,
) -> None:
    """Stop the scope when the launcher or a lock-holding descendant is still around.

    Signal a dead launcher's process group before ``stop_instance``. A stale
    launcher pid makes that helper skip its child sweep, so the group has to be
    cleared first or a descendant can keep the flock after the descriptor is gone.
    """
    if launcher_exited and group is not None:
        _signal_saved_process_group(*group)
    stop_instance(scope, base_dir=base_dir, timeout=_DEFAULT_STOP_TIMEOUT, force=True)
    if not launcher_exited and group is not None and _process_still_alive(proc, scope, base_dir):
        _signal_saved_process_group(*group)
        # SIGKILL returns before the launcher has been reaped. Wait before deciding
        # whether to tell the user the process is still running.
        with contextlib.suppress(subprocess.TimeoutExpired):
            proc.wait(timeout=_SIGKILL_WAIT_TIMEOUT)
    if _process_still_alive(proc, scope, base_dir):
        typer.echo(
            f"Service process is still running (pid {proc.pid}).\n"
            "Stop it with: nemo services stop --force\n"
            "Or restart with:    nemo services restart",
            err=True,
        )
    elif not launcher_exited:
        typer.echo(f"The service process was stopped (pid {proc.pid}).", err=True)


def _fail_not_ready(
    proc: subprocess.Popen[bytes],
    *,
    scope: str,
    base_dir: Path | None,
    timeout: int,
    group: tuple[int, float] | None,
) -> NoReturn:
    """Report a failed background start and release a leftover instance lock."""
    exit_code = proc.poll()
    if exit_code is not None:
        typer.echo(f"Service process exited early (exit code {exit_code})", err=True)
    else:
        typer.echo(f"Platform did not become ready within {timeout}s", err=True)
    lock_held = exit_code is not None and is_instance_alive(scope, base_dir=base_dir)
    # The flock may not be visible yet when the launcher has just exited.
    # Signal the saved group anyway so a descendant cannot lock the scope later.
    if exit_code is not None and group is not None and not lock_held:
        _signal_saved_process_group(*group)
        lock_held = is_instance_alive(scope, base_dir=base_dir)
    if exit_code is None or lock_held:
        _release_stuck_instance(
            proc,
            scope=scope,
            base_dir=base_dir,
            group=group,
            launcher_exited=exit_code is not None,
        )
    log = log_path_for(scope, base_dir=base_dir)
    typer.echo(f"Check {log} for details.", err=True)
    raise typer.Exit(1)


def _fail_already_running(scope: str, base_dir: Path | None) -> NoReturn:
    """Print 'already running' error and raise ``typer.Exit(1)``."""
    desc = read_descriptor(scope, base_dir=base_dir)
    pid_info = f" (pid {desc.pid})" if desc else ""
    typer.echo(
        f"Instance '{scope}' is already running{pid_info}.\n"
        "Stop it first with: nemo services stop\n"
        "Or restart with:    nemo services restart",
        err=True,
    )
    raise typer.Exit(1)


def _fail_port_conflict(conflict: PortConflict) -> NoReturn:
    """Print port conflict error on stderr and raise ``typer.Exit(1)``."""
    lines = format_port_conflict(conflict)
    typer.echo(lines[0], err=True)
    for line in lines[1:]:
        typer.echo(f"  {line}", err=True)
    raise typer.Exit(1)


def _ensure_port_available(host: str, port: int, scope: str, *, base_dir: Path | None) -> None:
    conflict = check_port_available_for_start(host, port, scope, base_dir=base_dir)
    if conflict is not None:
        _fail_port_conflict(conflict)


# ---------------------------------------------------------------------------
# run (foreground)
# ---------------------------------------------------------------------------


# Studio preselects it for agent configs that use ${NEMO_DEFAULT_MODEL}.
def _export_default_model() -> None:
    from nemo_helix_ext.config import get_context

    try:
        default_model = get_context().default_model
    except (OSError, ValueError) as error:
        logger.warning("Not passing the nemo setup default model to Studio: %s", error)
        return
    if default_model and not os.environ.get("NEMO_DEFAULT_MODEL"):
        os.environ["NEMO_DEFAULT_MODEL"] = default_model


@services_app.command("run")
def run_services(
    services: Annotated[
        str | None,
        typer.Option(
            "--services",
            help="Comma-separated services to run, e.g. models,entities,jobs. Defaults to all available services.",
        ),
    ] = None,
    service_group: Annotated[
        str | None,
        typer.Option(
            "--service-group",
            help="Run a predefined service group. Cannot be combined with --services.",
        ),
    ] = None,
    controllers: Annotated[
        str | None,
        typer.Option(
            "--controllers",
            help=(
                "Comma-separated controller names. These match GET /status "
                "controllers.status keys, for example jobs,models."
            ),
        ),
    ] = None,
    controller_group: Annotated[
        str | None,
        typer.Option(
            "--controller-group",
            help="Run a predefined controller group. Cannot be combined with --controllers.",
        ),
    ] = None,
    sidecars: Annotated[
        str | None,
        typer.Option(
            "--sidecars",
            help="Comma-separated sidecars to run, e.g. adapters,cache.",
        ),
    ] = None,
    config: Annotated[
        str | None,
        typer.Option("--config", help="Path to a platform configuration YAML file."),
    ] = None,
    host: Annotated[str, typer.Option("--host", help="Host to bind to.")] = DEFAULT_LOCAL_SERVICES_BIND_HOST,
    port: Annotated[int, typer.Option("--port", help="Port to bind to.")] = _DEFAULT_PORT,
    keep_alive_timeout_seconds: Annotated[
        int,
        typer.Option(
            "--keep-alive-timeout-seconds",
            min=1,
            help="Seconds Uvicorn keeps idle HTTP connections open.",
        ),
    ] = DEFAULT_UVICORN_KEEP_ALIVE_TIMEOUT_SECONDS,
    tls_cert_file: _TlsCertFile = None,
    tls_key_file: _TlsKeyFile = None,
    instance: Annotated[
        str | None,
        typer.Option(
            "--instance", help="Instance name. Defaults to a name derived from the working directory and port."
        ),
    ] = None,
) -> None:
    """Run Helix services in the foreground.  Ctrl-C to stop."""
    _require_services_extra()
    _warn_bind_all(host)

    scope = compute_scope(port=port, explicit_scope=instance)
    base_dir_str = _effective_base_dir()
    base_dir = Path(base_dir_str) if base_dir_str else None

    _ensure_port_available(host, port, scope, base_dir=base_dir)

    platform_config = _build_app_config(
        services=_parse_csv_option(services),
        service_group=service_group,
        controllers=_parse_csv_option(controllers),
        controller_group=controller_group,
        sidecars=_parse_csv_option(sidecars),
        config_path=config,
        scope=scope,
        host=host,
        port=port,
        keep_alive_timeout_seconds=keep_alive_timeout_seconds,
        state_root=base_dir,
        tls_cert_file=tls_cert_file,
        tls_key_file=tls_key_file,
    )
    require_docker_for_default_local(platform_config)

    try:
        lock_fd = acquire_lock(scope, base_dir=base_dir)
    except InstanceAlreadyRunningError:
        _fail_already_running(scope, base_dir)

    # _NHX_LAUNCH_MODE is set by start_background() when this process was
    # spawned via ``nemo services start``.  Without it we default to
    # "foreground", which protects interactive ``run`` sessions from being
    # killed by ``stop``.
    mode = "background" if os.environ.get("_NHX_LAUNCH_MODE") == "background" else "foreground"

    desc = InstanceDescriptor.from_config(
        platform_config,
        mode=mode,
        pid=os.getpid(),
    )
    write_descriptor(desc, base_dir=base_dir)

    def _cleanup() -> None:
        remove_descriptor(scope, base_dir=base_dir)
        try:
            os.close(lock_fd)
        except OSError:
            pass

    _export_default_model()

    from nhx.platform_runner.run import run_platform

    run_platform(
        config=platform_config,
        on_shutdown=_cleanup,
    )


# ---------------------------------------------------------------------------
# start (background)
# ---------------------------------------------------------------------------


@services_app.command("start")
def start_services(
    services: Annotated[
        str | None,
        typer.Option(
            "--services",
            help="Comma-separated services to run, e.g. models,entities,jobs.",
        ),
    ] = None,
    service_group: Annotated[
        str | None,
        typer.Option(
            "--service-group",
            help="Run a predefined service group. Cannot be combined with --services.",
        ),
    ] = None,
    controllers: Annotated[
        str | None,
        typer.Option(
            "--controllers",
            help=(
                "Comma-separated controller names. These match GET /status "
                "controllers.status keys, for example jobs,models."
            ),
        ),
    ] = None,
    controller_group: Annotated[
        str | None,
        typer.Option(
            "--controller-group",
            help="Run a predefined controller group. Cannot be combined with --controllers.",
        ),
    ] = None,
    sidecars: Annotated[
        str | None,
        typer.Option(
            "--sidecars",
            help="Comma-separated sidecars to run, e.g. adapters,cache.",
        ),
    ] = None,
    config: Annotated[
        str | None,
        typer.Option("--config", help="Path to a platform configuration YAML file."),
    ] = None,
    host: Annotated[str, typer.Option("--host", help="Host to bind to.")] = DEFAULT_LOCAL_SERVICES_BIND_HOST,
    port: Annotated[int, typer.Option("--port", help="Port to bind to.")] = _DEFAULT_PORT,
    keep_alive_timeout_seconds: Annotated[
        int,
        typer.Option(
            "--keep-alive-timeout-seconds",
            min=1,
            help="Seconds Uvicorn keeps idle HTTP connections open.",
        ),
    ] = DEFAULT_UVICORN_KEEP_ALIVE_TIMEOUT_SECONDS,
    tls_cert_file: _TlsCertFile = None,
    tls_key_file: _TlsKeyFile = None,
    instance: Annotated[
        str | None,
        typer.Option(
            "--instance", help="Instance name. Defaults to a name derived from the working directory and port."
        ),
    ] = None,
    ready_timeout: Annotated[
        int,
        typer.Option(
            "--ready-timeout",
            min=1,
            help="Seconds to wait for platform readiness.",
        ),
    ] = _HEALTH_TIMEOUT_SECONDS,
) -> None:
    """Start Helix services in the background.

    Detaches the process, polls /status, then returns.

    Examples:
      nemo services start
      nemo services start --services entities,models --port 9090
      nemo services start --ready-timeout 360
    """
    _require_services_extra()
    if services is not None and service_group is not None:
        raise typer.BadParameter("Cannot combine --services with --service-group.")
    if controllers is not None and controller_group is not None:
        raise typer.BadParameter("Cannot combine --controllers with --controller-group.")
    _warn_bind_all(host)

    scope = compute_scope(port=port, explicit_scope=instance)
    base_dir_str = _effective_base_dir()
    base_dir = Path(base_dir_str) if base_dir_str else None

    if is_instance_alive(scope, base_dir=base_dir):
        _fail_already_running(scope, base_dir)

    _ensure_port_available(host, port, scope, base_dir=base_dir)

    platform_config = _build_app_config(
        services=_parse_csv_option(services),
        service_group=service_group,
        controllers=_parse_csv_option(controllers),
        controller_group=controller_group,
        sidecars=_parse_csv_option(sidecars),
        config_path=config,
        scope=scope,
        host=host,
        port=port,
        keep_alive_timeout_seconds=keep_alive_timeout_seconds,
        state_root=base_dir,
        tls_cert_file=tls_cert_file,
        tls_key_file=tls_key_file,
    )
    require_docker_for_default_local(platform_config)

    typer.echo("Starting Helix services...")
    proc = start_background(platform_config)
    group = _saved_process_group(proc)

    if not _wait_for_healthy(host, port, timeout=ready_timeout, proc=proc, tls=platform_config.tls is not None):
        _fail_not_ready(proc, scope=scope, base_dir=base_dir, timeout=ready_timeout, group=group)

    typer.echo(f"Platform services started (pid {proc.pid}, scope {scope})")


# ---------------------------------------------------------------------------
# stop
# ---------------------------------------------------------------------------


@services_app.command("stop")
def stop_services_cmd(
    timeout: Annotated[
        float,
        typer.Option("--timeout", help="Seconds to wait before SIGKILL."),
    ] = _DEFAULT_STOP_TIMEOUT,
    instance: Annotated[
        str | None,
        typer.Option(
            "--instance", help="Instance name. Defaults to a name derived from the working directory and port."
        ),
    ] = None,
    port: Annotated[
        int,
        typer.Option("--port", help="Port (used for scope computation if --instance not given)."),
    ] = _DEFAULT_PORT,
    force: Annotated[
        bool,
        typer.Option("--force", help="Stop even if the instance is running in the foreground."),
    ] = False,
) -> None:
    """Stop running Helix services.

    Sends SIGTERM to the running service process and waits for it to exit.
    Falls back to SIGKILL after a timeout.  Foreground instances (started
    with ``run``) are protected; use ``--force`` to override.

    Examples:
      nemo services stop
      nemo services stop --timeout 60
    """
    scope = compute_scope(port=port, explicit_scope=instance)
    base_dir_str = _effective_base_dir()
    base_dir = Path(base_dir_str) if base_dir_str else None

    try:
        result = stop_instance(scope, base_dir=base_dir, timeout=timeout, force=force)
    except ForegroundInstanceError as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(1) from None
    if not result.stopped_pids:
        typer.echo("Platform services are not running.")
        return
    pids_str = ", ".join(str(p) for p in result.stopped_pids)
    msg = f"Stopped Helix services (pid {pids_str})"
    if result.swept_children:
        n = len(result.swept_children)
        noun = "process" if n == 1 else "processes"
        msg += f" and {n} child {noun}"
    typer.echo(msg)
    typer.echo(f"Instance directory kept (logs preserved). Remove with: nemo services rm {scope}")


# ---------------------------------------------------------------------------
# restart
# ---------------------------------------------------------------------------


@services_app.command("restart")
def restart_services(
    services: Annotated[
        str | None,
        typer.Option(
            "--services",
            help="Comma-separated services to run. Overrides previous service set.",
        ),
    ] = None,
    service_group: Annotated[
        str | None,
        typer.Option(
            "--service-group",
            help="Run a predefined service group. Overrides previous setting.",
        ),
    ] = None,
    controllers: Annotated[
        str | None,
        typer.Option(
            "--controllers",
            help=(
                "Comma-separated controller names. These match GET /status "
                "controllers.status keys, for example jobs,models. Overrides the previous controller set."
            ),
        ),
    ] = None,
    controller_group: Annotated[
        str | None,
        typer.Option(
            "--controller-group",
            help="Run a predefined controller group. Overrides previous setting.",
        ),
    ] = None,
    sidecars: Annotated[
        str | None,
        typer.Option(
            "--sidecars",
            help="Comma-separated sidecars to run. Overrides previous setting.",
        ),
    ] = None,
    config: Annotated[
        str | None,
        typer.Option("--config", help="Path to a platform configuration YAML file."),
    ] = None,
    host: Annotated[
        str | None,
        typer.Option(
            "--host",
            help=f"Host to bind to. Defaults to previous value or {DEFAULT_LOCAL_SERVICES_BIND_HOST}.",
        ),
    ] = None,
    port: Annotated[
        int | None,
        typer.Option("--port", help="Port to bind to. Defaults to previous value or 8080."),
    ] = None,
    keep_alive_timeout_seconds: Annotated[
        int | None,
        typer.Option(
            "--keep-alive-timeout-seconds",
            min=1,
            help="Seconds Uvicorn keeps idle HTTP connections open. Defaults to the previous value or 10.",
        ),
    ] = None,
    tls_cert_file: _TlsCertFile = None,
    tls_key_file: _TlsKeyFile = None,
    instance: Annotated[
        str | None,
        typer.Option(
            "--instance", help="Instance name. Defaults to a name derived from the working directory and port."
        ),
    ] = None,
    ready_timeout: Annotated[
        int,
        typer.Option(
            "--ready-timeout",
            min=1,
            help="Seconds to wait for platform readiness.",
        ),
    ] = _HEALTH_TIMEOUT_SECONDS,
) -> None:
    """Restart Helix services.

    Stops any running services and relaunches them.  Without flags, preserves
    the service set from the previous run.  Errors if no previously tracked
    instance exists for the computed scope; does not start a fresh instance.

    Examples:
      nemo services restart
      nemo services restart --services entities,models,agents
      nemo services restart --ready-timeout 360
    """
    _require_services_extra()
    if services is not None and service_group is not None:
        raise typer.BadParameter("Cannot combine --services with --service-group.")
    if controllers is not None and controller_group is not None:
        raise typer.BadParameter("Cannot combine --controllers with --controller-group.")

    base_dir_str = _effective_base_dir()
    base_dir = Path(base_dir_str) if base_dir_str else None

    if instance is not None or port is not None:
        effective_scope_port = port if port is not None else _DEFAULT_PORT
        scope = compute_scope(port=effective_scope_port, explicit_scope=instance)
    else:
        scope = _find_sole_running_scope(base_dir)

    prev = read_descriptor(scope, base_dir=base_dir)
    if not is_instance_alive(scope, base_dir=base_dir) and prev is None:
        typer.echo(
            f"No instance found for scope '{scope}'.\nUse `nemo services start` to launch a new instance.",
            err=True,
        )
        raise typer.Exit(1)

    previous_config = prev.config if prev else None
    effective_services = _parse_csv_option(services) if services is not None else None
    if services is None and previous_config is not None:
        effective_services = previous_config.services
    effective_service_group = service_group if service_group is not None else None
    if service_group is None and previous_config is not None:
        effective_service_group = previous_config.service_group
    effective_controllers = _parse_csv_option(controllers) if controllers is not None else None
    if controllers is None and previous_config is not None:
        effective_controllers = previous_config.controllers
    effective_controller_group = controller_group if controller_group is not None else None
    if controller_group is None and previous_config is not None:
        effective_controller_group = previous_config.controller_group
    effective_sidecars = _parse_csv_option(sidecars) if sidecars is not None else None
    if sidecars is None and previous_config is not None:
        effective_sidecars = previous_config.sidecars
    effective_config = config if config is not None else (previous_config.config_path if previous_config else None)
    effective_host = (
        host if host is not None else (previous_config.host if previous_config else DEFAULT_LOCAL_SERVICES_BIND_HOST)
    )
    effective_port = port if port is not None else (previous_config.port if previous_config else _DEFAULT_PORT)
    effective_keep_alive_timeout_seconds = (
        keep_alive_timeout_seconds
        if keep_alive_timeout_seconds is not None
        else (
            previous_config.keep_alive_timeout_seconds
            if previous_config
            else DEFAULT_UVICORN_KEEP_ALIVE_TIMEOUT_SECONDS
        )
    )

    # Keep serving HTTPS after a restart: a TLS instance must never come back on plain HTTP.
    effective_tls_cert_file = (
        tls_cert_file if tls_cert_file is not None else (previous_config.tls_cert_file if previous_config else None)
    )
    effective_tls_key_file = (
        tls_key_file if tls_key_file is not None else (previous_config.tls_key_file if previous_config else None)
    )

    platform_config = _build_app_config(
        services=effective_services,
        service_group=effective_service_group,
        controllers=effective_controllers,
        controller_group=effective_controller_group,
        sidecars=effective_sidecars,
        config_path=effective_config,
        scope=scope,
        host=effective_host,
        port=effective_port,
        keep_alive_timeout_seconds=effective_keep_alive_timeout_seconds,
        state_root=base_dir,
        tls_cert_file=effective_tls_cert_file,
        tls_key_file=effective_tls_key_file,
    )
    # Preflight before stop so a missing Docker daemon does not tear down a healthy instance.
    require_docker_for_default_local(platform_config)

    typer.echo("Stopping Helix services...")
    # restart always produces a background instance, so force=True is
    # appropriate even for foreground targets.
    stop_instance(scope, base_dir=base_dir, force=True)

    _warn_bind_all(effective_host)

    _ensure_port_available(effective_host, effective_port, scope, base_dir=base_dir)

    typer.echo("Starting Helix services...")
    proc = start_background(platform_config)
    group = _saved_process_group(proc)

    if not _wait_for_healthy(
        effective_host, effective_port, timeout=ready_timeout, proc=proc, tls=platform_config.tls is not None
    ):
        _fail_not_ready(proc, scope=scope, base_dir=base_dir, timeout=ready_timeout, group=group)

    typer.echo(f"Platform services restarted (pid {proc.pid})")


# ---------------------------------------------------------------------------
# status
# ---------------------------------------------------------------------------


@services_app.command("status")
def status_services(
    instance: Annotated[
        str | None,
        typer.Option(
            "--instance", help="Instance name. Defaults to a name derived from the working directory and port."
        ),
    ] = None,
    port: Annotated[
        int,
        typer.Option("--port", help="Port (used for scope computation if --instance not given)."),
    ] = _DEFAULT_PORT,
) -> None:
    """Show status of the Helix services instance for this scope."""
    scope = compute_scope(port=port, explicit_scope=instance)
    base_dir_str = _effective_base_dir()
    base_dir = Path(base_dir_str) if base_dir_str else None

    alive = is_instance_alive(scope, base_dir=base_dir)
    desc = read_descriptor(scope, base_dir=base_dir)

    if not alive:
        if desc:
            remove_descriptor(scope, base_dir=base_dir)
        typer.echo(f"No running instance for scope '{scope}'.")
        return

    if desc is None:
        typer.echo(f"Instance '{scope}' has a held lock but no descriptor.")
        return

    uptime = ""
    if desc.started_at:
        try:
            started = datetime.fromisoformat(desc.started_at)
            delta = datetime.now(timezone.utc) - started
            minutes, seconds = divmod(int(delta.total_seconds()), 60)
            hours, minutes = divmod(minutes, 60)
            uptime = f"{hours}h{minutes:02d}m{seconds:02d}s"
        except ValueError:
            uptime = "unknown"

    healthy = _wait_for_healthy(
        desc.config.host, desc.config.port, timeout=3, poll_interval=0.5, tls=desc.config.tls is not None
    )
    health_str = "healthy" if healthy else "unhealthy"

    typer.echo(f"Scope:    {desc.config.scope}")
    typer.echo(f"PID:      {desc.pid}")
    typer.echo(f"Mode:     {desc.mode}")
    typer.echo(f"Address:  {desc.config.host}:{desc.config.port}")
    typer.echo(f"Uptime:   {uptime}")
    typer.echo(f"Health:   {health_str}")
    log = log_path_for(scope, base_dir=base_dir)
    if log.exists():
        typer.echo(f"Log:      {log}")


def _format_log_size(num_bytes: int) -> str:
    if num_bytes < 1024:
        return f"{num_bytes}B"
    return f"{num_bytes / 1024:.1f}KB"


def _print_instance_table(instances: list[InstanceInfo]) -> None:
    typer.echo(f"{'SCOPE':<25} {'STATUS':<10} {'PID':<10} {'ADDRESS':<25} {'MODE':<12}")
    for info in instances:
        status = "running" if info.alive else "stopped"
        pid = addr = mode = "-"
        if info.descriptor:
            pid = str(info.descriptor.pid)
            addr = f"{info.descriptor.config.host}:{info.descriptor.config.port}"
            mode = info.descriptor.mode
        typer.echo(f"{info.scope:<25} {status:<10} {pid:<10} {addr:<25} {mode:<12}")


def _resolve_rm_scope(scope: str | None, instance: str | None) -> str:
    effective_scope = scope or instance
    if effective_scope is None:
        typer.echo("Scope required. Usage: nemo services rm <scope>", err=True)
        raise typer.Exit(1)
    if scope is not None and instance is not None and scope != instance:
        raise typer.BadParameter("Cannot pass different values for SCOPE and --instance.")
    return effective_scope


# ---------------------------------------------------------------------------
# ls (list instances)
# ---------------------------------------------------------------------------


@services_app.command("ls")
def ls_services(
    show_all: Annotated[
        bool,
        typer.Option("--all", "-a", help="Include stopped instance directories (like docker ps -a)."),
    ] = False,
) -> None:
    """List service instances on this host.

    By default shows running instances only.  Use ``--all`` to include stopped
    instance directories that still have logs on disk.

    Examples:
      nemo services ls
      nemo services ls --all
    """
    base_dir_str = _effective_base_dir()
    base_dir = Path(base_dir_str) if base_dir_str else None

    instances = list_instances(base_dir=base_dir)
    if show_all:
        visible = instances
        if not visible:
            typer.echo("No instances found.")
            return
        _print_instance_table(visible)
        stopped = [info for info in visible if not info.alive]
        if stopped:
            noun = "stopped instance directory" if len(stopped) == 1 else "stopped instance directories"
            typer.echo(f"\n{len(stopped)} {noun}. Remove with: nemo services prune  (or: nemo services rm <scope>)")
        return

    running = [info for info in instances if info.alive]
    if not running:
        stopped_count = sum(1 for info in instances if not info.alive)
        if stopped_count:
            typer.echo("No running instances.")
            noun = "stopped instance directory" if stopped_count == 1 else "stopped instance directories"
            typer.echo(
                f"{stopped_count} {noun} on disk. "
                "List with: nemo services ls --all  |  Remove with: nemo services prune"
            )
        else:
            typer.echo("No running instances.")
        return

    _print_instance_table(running)


# ---------------------------------------------------------------------------
# rm (remove stopped instance directory)
# ---------------------------------------------------------------------------


@services_app.command("rm")
def rm_services(
    scope: Annotated[
        str | None,
        typer.Argument(help="Instance scope from 'nemo services ls --all'."),
    ] = None,
    instance: Annotated[
        str | None,
        typer.Option(
            "--instance",
            help="Scope from 'nemo services ls --all' (same value as the SCOPE positional).",
        ),
    ] = None,
) -> None:
    """Remove a stopped instance directory and its logs.

    The scope must match a row from ``nemo services ls --all``.  Running
    instances are refused; stop them first.

    Unlike ``run``/``start``, ``--instance`` here does not derive a scope from
    cwd and port — it is an alternate spelling for the ``SCOPE`` argument.

    Examples:
      nemo services rm abc12345-8080
      nemo services rm --instance abc12345-8080
    """
    effective_scope = _resolve_rm_scope(scope, instance)
    base_dir_str = _effective_base_dir()
    base_dir = Path(base_dir_str) if base_dir_str else None

    try:
        removed = remove_instance(effective_scope, base_dir=base_dir)
    except InstanceStillRunningError as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(1) from None
    except ValueError as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(1) from None

    if not removed:
        typer.echo(f"No stopped instance directory found for scope '{effective_scope}'.", err=True)
        raise typer.Exit(1)
    typer.echo(f"Removed instance '{effective_scope}'.")


# ---------------------------------------------------------------------------
# prune (remove all stopped instance directories)
# ---------------------------------------------------------------------------


@services_app.command("prune")
def prune_services(
    force: Annotated[
        bool,
        typer.Option("--force", help="Remove without confirmation."),
    ] = False,
) -> None:
    """Remove all stopped instance directories on this host.

    Stopped instance directories may include service logs from prior runs.  Logs are
    deleted with the instance directory.

    Examples:
      nemo services prune
      nemo services prune --force
    """
    base_dir_str = _effective_base_dir()
    base_dir = Path(base_dir_str) if base_dir_str else None

    stopped = [info for info in list_instances(base_dir=base_dir) if not info.alive]
    if not stopped:
        typer.echo("No stopped instance directories to remove.")
        return

    typer.echo("The following stopped instance directories will be removed:")
    for info in stopped:
        log_bytes = instance_log_bytes(info.scope, base_dir=base_dir)
        if log_bytes:
            typer.echo(f"  {info.scope}  (logs: {_format_log_size(log_bytes)})")
        else:
            typer.echo(f"  {info.scope}  (no logs)")

    if not force and not typer.confirm("Remove stopped instance directories?", default=False):
        typer.echo("Prune cancelled.")
        return

    removed = prune_instances(base_dir=base_dir)
    if not removed:
        typer.echo("No stopped instance directories to remove.")
        return
    if len(removed) == 1:
        typer.echo(f"Removed stopped instance directory: {removed[0]}")
    else:
        scopes = ", ".join(removed)
        typer.echo(f"Removed {len(removed)} stopped instance directories: {scopes}")


# ---------------------------------------------------------------------------
# logs
# ---------------------------------------------------------------------------


@services_app.command("logs")
def logs_services(
    path_only: Annotated[
        bool,
        typer.Option("--path", help="Print the log file path instead of tailing."),
    ] = False,
    lines: Annotated[
        int,
        typer.Option("-n", "--lines", min=1, help="Number of lines to show from end of log."),
    ] = 50,
    instance: Annotated[
        str | None,
        typer.Option(
            "--instance", help="Instance name. Defaults to a name derived from the working directory and port."
        ),
    ] = None,
    port: Annotated[
        int,
        typer.Option("--port", help="Port (used for scope computation if --instance not given)."),
    ] = _DEFAULT_PORT,
) -> None:
    """Show or locate the service log file.

    Examples:
      nemo services logs
      nemo services logs --path
      nemo services logs -n 100
    """
    scope = compute_scope(port=port, explicit_scope=instance)
    base_dir_str = _effective_base_dir()
    base_dir = Path(base_dir_str) if base_dir_str else None

    log = log_path_for(scope, base_dir=base_dir)
    if path_only:
        typer.echo(str(log))
        return
    if not log.exists():
        typer.echo(f"No log file found at {log}")
        return
    from collections import deque

    with open(log) as f:
        tail = deque(f, maxlen=lines)
    for line in tail:
        typer.echo(line, nl=False)
