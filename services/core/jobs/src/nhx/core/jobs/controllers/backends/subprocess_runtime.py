# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

import json
import logging
import os
import re
import threading
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timezone
from http.client import HTTPException
from pathlib import Path
from time import time_ns
from typing import IO, Any
from urllib.error import HTTPError, URLError
from urllib.parse import quote, unquote, urlparse
from urllib.request import Request, urlopen

import httpx
import requests
from nemo_helix_plugin.auth import ServiceAttributes
from nemo_helix_plugin.client.auth import TokenProvider
from nemo_helix_plugin.client.constants import (
    ACCESS_TOKEN_ENVVAR,
    ACCESS_TOKEN_FILE_ENVVAR,
    WORKLOAD_IDENTITY_TOKEN_FILE_ENVVAR,
)
from nemo_helix_plugin.client.oidc_factory import resolve_workload_exchange_provider
from nhx.common.auth.models import NHX_PRINCIPAL_ENVVAR, Principal
from nhx.common.auth.workload_tokens import ServiceWorkloadAccessTokenProvider, issue_subprocess_job_access_token
from nhx.common.config import get_auth_config
from nhx.common.jobs.constants import NEMO_JOB_SECRETS_ENVVAR
from nhx.common.platform_endpoint import parse_platform_endpoint, require_authorization_header_endpoint
from opentelemetry._logs import Logger
from opentelemetry._logs.severity import SeverityNumber
from opentelemetry.exporter.otlp.proto.http._log_exporter import OTLPLogExporter
from opentelemetry.sdk._logs import LoggerProvider
from opentelemetry.sdk._logs.export import BatchLogRecordProcessor
from opentelemetry.sdk.environment_variables import (
    OTEL_BLRP_MAX_EXPORT_BATCH_SIZE,
    OTEL_BLRP_MAX_QUEUE_SIZE,
    OTEL_BLRP_SCHEDULE_DELAY,
)
from opentelemetry.sdk.resources import Resource
from pydantic import BaseModel, StrictStr, ValidationError

logger = logging.getLogger(__name__)

NHX_JOB_LAUNCHER_OTLP_LOGS_ENDPOINT_ENVVAR = "NHX_JOB_LAUNCHER_OTLP_LOGS_ENDPOINT"
NHX_JOB_LAUNCHER_OTLP_LOGS_SOCKET_PATH_ENVVAR = "NHX_JOB_LAUNCHER_OTLP_LOGS_SOCKET_PATH"
NHX_JOB_LAUNCHER_OTLP_LOGS_TRANSPORT_ENVVAR = "NHX_JOB_LAUNCHER_OTLP_LOGS_TRANSPORT"
# Each OTLP export becomes at least one parquet file per job task in Files, so export cadence
# drives file count (and tail-read latency) for long jobs. The OTEL SDK default of 5s/512
# records produces many tiny files; these settings are overridable via the job env.
NHX_JOB_LOG_EXPORT_INTERVAL_MS_ENVVAR = "NHX_JOB_LOG_EXPORT_INTERVAL_MS"
NHX_JOB_LOG_EXPORT_MAX_BATCH_SIZE_ENVVAR = "NHX_JOB_LOG_EXPORT_MAX_BATCH_SIZE"
DEFAULT_LOG_EXPORT_INTERVAL_MS = 5_000
DEFAULT_LOG_EXPORT_MAX_BATCH_SIZE = 2048
# The batch size comes from the job env but the logger runs in the controller; the queue is 4x this.
MAX_LOG_EXPORT_MAX_BATCH_SIZE = 8192


@dataclass(frozen=True)
class SecretReference:
    env_var_name: str
    workspace: str
    secret_name: str
    secret_id: str | None
    """The ID the Secret had when the Job was authorized; ``None`` for the environment-backed default NGC API key."""


class _SecretAccess(BaseModel):
    """The fields of a Secrets ``/access`` response that injection uses.

    ``id`` is required: a response that omits it is malformed, not the explicit null of the env-backed default NGC key.
    """

    id: StrictStr | None
    value: StrictStr


@dataclass
class SubprocessOtelLogger:
    logger: Logger
    provider: LoggerProvider

    def emit(self, message: str, stream_name: str) -> None:
        severity_number = SeverityNumber.INFO if stream_name == "stdout" else SeverityNumber.ERROR
        severity_text = "INFO" if stream_name == "stdout" else "ERROR"
        self.logger.emit(
            body=message,
            timestamp=time_ns(),
            severity_number=severity_number,
            severity_text=severity_text,
            attributes={"stream": stream_name},
        )

    def close(self) -> None:
        self.provider.force_flush()
        self.provider.shutdown()


class _OTLPLogSession(requests.Session):
    token_provider: TokenProvider | None = None

    def _with_bearer(self, headers: Any) -> Any:
        if self.token_provider is None:
            return headers
        # OTel 1.45 merges ambient OTEL_EXPORTER_OTLP_*_HEADERS in, so drop principal headers riding along.
        kept = {key: value for key, value in (headers or {}).items() if not key.lower().startswith("x-nhx-")}
        # A job may run longer than the token TTL. Resolve a bearer for each batch, including retries.
        return {**kept, "Authorization": f"Bearer {self.token_provider.get_access_token()}"}

    # OTel's exporter calls request() directly since 1.45, so post() alone would miss it.
    def request(self, method: Any, url: Any, *args: Any, **kwargs: Any) -> requests.Response:
        kwargs["headers"] = self._with_bearer(kwargs.get("headers"))
        return super().request(method, url, *args, **kwargs)


class _UnixSocketOTLPSession(_OTLPLogSession):
    def __init__(self, socket_path: str) -> None:
        super().__init__()
        self._client = httpx.Client(
            transport=httpx.HTTPTransport(uds=socket_path),
            max_redirects=0,
        )

    def request(
        self,
        method: Any,
        url: Any,
        params: Any = None,
        data: Any = None,
        headers: Any = None,
        cookies: Any = None,
        files: Any = None,
        auth: Any = None,
        timeout: Any = None,
        allow_redirects: bool = True,
        proxies: Any = None,
        hooks: Any = None,
        stream: Any = None,
        verify: Any = None,
        cert: Any = None,
        json: Any = None,
    ) -> requests.Response:
        try:
            response = self._client.request(
                str(method),
                str(url),
                params=params,
                content=data,
                headers=_merge_headers(self.headers, self._with_bearer(headers)),
                json=json,
                timeout=timeout,
                follow_redirects=allow_redirects,
            )
        except httpx.TimeoutException as error:
            raise requests.exceptions.Timeout(str(error)) from error
        except httpx.TransportError as error:
            raise requests.exceptions.ConnectionError(str(error)) from error
        except httpx.HTTPError as error:
            raise requests.exceptions.RequestException(str(error)) from error
        return _to_requests_response(response)

    def close(self) -> None:
        self._client.close()
        super().close()


def _merge_headers(base_headers: Mapping[Any, Any], extra_headers: Any) -> dict[str, str]:
    headers = {str(key): str(value) for key, value in base_headers.items()}
    if extra_headers is None:
        return headers
    if isinstance(extra_headers, Mapping):
        headers.update({str(key): str(value) for key, value in extra_headers.items()})
        return headers
    headers.update({str(key): str(value) for key, value in extra_headers})
    return headers


def _to_requests_response(response: httpx.Response) -> requests.Response:
    requests_response = requests.Response()
    requests_response.status_code = response.status_code
    requests_response.reason = response.reason_phrase
    requests_response.url = str(response.url)
    requests_response.headers.update(response.headers)
    requests_response._content = response.content
    requests_response.encoding = response.encoding
    return requests_response


# The names the Jobs service accepts for from_secret variables, and the IDs the entity store generates (empty is
# the env-backed default NGC key's binding). ASCII only, as in the Go jobs-launcher.
_ENVIRONMENT_VARIABLE_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*", re.ASCII)
_RECORDED_SECRET_ID = re.compile(r"[A-Za-z0-9_.-]*", re.ASCII)
# A percent-encoded workspace or name: unreserved characters and %XX escapes only.
_ENCODED_REFERENCE_SEGMENT = re.compile(r"(?:[A-Za-z0-9_.~-]|%[0-9A-Fa-f]{2})+", re.ASCII)


def parse_secret_references(secrets_env: str) -> list[SecretReference]:
    """Parse ``NEMO_JOB_SECRETS``: ``ENV=workspace/name#id`` entries separated by commas.

    The grammar matches the Go jobs-launcher's exactly, and both run the cases in
    ``jobs-launcher/cmd/testdata/secret_references.json``: entries may be padded with spaces and tabs only, the
    reference has exactly one ``=`` and one ``/``, the workspace and name are percent-encoded (and decode to valid
    UTF-8 with no ``/``), and the ID after the ``#`` holds only the characters the entity
    store uses. An entry without ``#`` was authorized before Jobs recorded Secret IDs and is refused.
    """
    if not secrets_env:
        return []

    references: list[SecretReference] = []
    for pair in secrets_env.split(","):
        pair = pair.strip(" \t")
        if not pair:
            continue
        if pair.count("=") != 1:
            raise ValueError(
                f"invalid secret reference format: {pair} (expected ENV_VAR=workspace/secret_name#secret_id)"
            )
        env_var_name, _, reference = pair.partition("=")
        if not _ENVIRONMENT_VARIABLE_NAME.fullmatch(env_var_name):
            raise ValueError(f"invalid environment variable name in secret reference: {env_var_name!r}")
        secret_ref, bound, secret_id = reference.rpartition("#")
        if not bound:
            raise ValueError(
                f"secret {reference} for {env_var_name}: no Secret ID was recorded when the job was authorized, so it "
                "cannot be confirmed as the Secret the job was given. Resubmit the job."
            )
        if not _RECORDED_SECRET_ID.fullmatch(secret_id):
            raise ValueError(f"invalid secret ID in secret reference for {env_var_name}: {secret_id!r}")
        encoded_workspace, slash, encoded_name = secret_ref.partition("/")
        workspace = _decode_reference_segment(encoded_workspace)
        secret_name = _decode_reference_segment(encoded_name)
        if not slash or workspace is None or secret_name is None:
            raise ValueError(f"invalid secret reference format: {secret_ref!r} (expected workspace/secret_name)")
        references.append(
            SecretReference(
                env_var_name=env_var_name,
                workspace=workspace,
                secret_name=secret_name,
                secret_id=secret_id or None,
            )
        )
    return references


def _decode_reference_segment(segment: str) -> str | None:
    """Decode a percent-encoded workspace or name, or ``None`` if it is malformed.

    Malformed: anything but unreserved characters and ``%XX`` escapes, invalid UTF-8, or a decoded ``/``. The Go
    jobs-launcher applies the same rules. Other decoded characters are allowed: the fetch encodes them again.
    """
    if not _ENCODED_REFERENCE_SEGMENT.fullmatch(segment):
        return None
    try:
        decoded = unquote(segment, errors="strict")
    except UnicodeDecodeError:
        return None
    if "/" in decoded:
        return None
    return decoded


def _mint_secret_fetch_access_token(principal: Principal | None) -> str | None:
    """Mint the controller credential for secret retrieval."""
    auth_config = get_auth_config()
    if not (auth_config.enabled and auth_config.oidc.workload is not None):
        return None
    on_behalf_of = principal.effective_principal if principal is not None and principal.id else None
    return ServiceWorkloadAccessTokenProvider(auth_config, "jobs", on_behalf_of).get_access_token()


def _mint_task_access_token(
    env: dict[str, str],
    task_id: str,
    service_attributes: ServiceAttributes,
    *,
    job_id: str | None,
    attempt_id: str | None,
) -> str | None:
    """The child's own credential: its task as the actor, its submitter as the subject, the Job's grant.

    *job_id* and *attempt_id* come from the step, never from *env*: the step's environment can set
    ``NEMO_JOB_UID`` and ``NEMO_JOB_ATTEMPT_ID``.
    """
    auth_config = get_auth_config()
    if not (auth_config.enabled and auth_config.oidc.workload is not None):
        return None
    principal = _principal_from_env(env)
    if principal is None or not principal.id:
        return None
    return issue_subprocess_job_access_token(
        auth_config,
        task_id=task_id,
        submitter=principal,
        job_id=job_id,
        attempt_id=attempt_id,
        service_attributes=service_attributes,
    )


def write_task_access_token(token_file: Path, token: str) -> None:
    """Atomically replace *token_file* with *token*, readable only by this user."""
    token_file.parent.mkdir(parents=True, exist_ok=True)
    tmp = token_file.with_name(f".{token_file.name}.tmp")
    # The child shares this uid and can pre-plant the temp path: refuse to follow or reuse anything there.
    tmp.unlink(missing_ok=True)
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        handle.write(token)
    os.replace(tmp, token_file)


def inject_subprocess_task_auth(
    env: dict[str, str],
    token_file: Path,
    service_attributes: ServiceAttributes,
    *,
    task_id: str,
    job_id: str | None,
    attempt_id: str | None,
) -> dict[str, str]:
    """Give the child a short-lived bearer token delegated from its job principal, via a rotatable file.

    The token identifies the task as the caller and the submitter as the delegated subject. It carries
    *service_attributes*, the step's grant, when it has one, and names the step's Job and attempt when
    it has both.
    Without workload token exchange or a submitter, the child gets no token.
    """
    env.pop(ACCESS_TOKEN_ENVVAR, None)
    env.pop(ACCESS_TOKEN_FILE_ENVVAR, None)
    if not (token := _mint_task_access_token(env, task_id, service_attributes, job_id=job_id, attempt_id=attempt_id)):
        return env
    write_task_access_token(token_file, token)
    env[ACCESS_TOKEN_FILE_ENVVAR] = str(token_file)
    return env


def task_access_token_refresh_interval() -> float:
    """Seconds between re-minting a child's token: half the token lifetime."""
    workload = get_auth_config().oidc.workload
    return (workload.token_ttl_seconds if workload is not None else 300) / 2


def refresh_subprocess_task_auth(
    env: dict[str, str],
    token_file: Path,
    service_attributes: ServiceAttributes,
    *,
    task_id: str,
    job_id: str | None,
    attempt_id: str | None,
) -> bool:
    """Re-mint the child's delegated token into *token_file*; the child re-reads it on each request.

    *service_attributes*, *job_id* and *attempt_id* are the controller's snapshot from step start, so a
    refresh signs the same grant, Job and attempt.

    ``False`` when there was nothing to mint, so the caller keeps retrying instead of treating it as rotated.
    """
    if not (token := _mint_task_access_token(env, task_id, service_attributes, job_id=job_id, attempt_id=attempt_id)):
        return False
    write_task_access_token(token_file, token)
    return True


def _access_token_from_env(env: dict[str, str]) -> str | None:
    token_file = env.get(ACCESS_TOKEN_FILE_ENVVAR)
    if not token_file:
        return None
    try:
        return Path(token_file).read_text(encoding="utf-8").strip() or None
    except OSError:
        return None


def inject_secret_env_vars(env: dict[str, str], *, secrets_url: str | None = None) -> dict[str, str]:
    secrets_env = env.get(NEMO_JOB_SECRETS_ENVVAR, "")
    references = parse_secret_references(secrets_env)
    if not references:
        return env

    api_base_url = secrets_url or env.get("NHX_SECRETS_URL", "")
    if not api_base_url:
        raise ValueError("NHX_SECRETS_URL is required when NEMO_JOB_SECRETS is set")
    _validate_http_url(api_base_url, "NHX_SECRETS_URL")

    principal = _principal_from_env(env)
    for reference in references:
        env[reference.env_var_name] = _fetch_secret(
            api_base_url=api_base_url,
            principal=principal,
            access_token=_access_token_from_env(env),
            workspace=reference.workspace,
            secret_name=reference.secret_name,
            secret_id=reference.secret_id,
        )
    return env


def start_log_capture(
    pipe: IO[str] | None,
    *,
    log_path: Path,
    log_lock: threading.Lock,
    otel_logger: SubprocessOtelLogger | None,
    stream_name: str,
    job: str,
    step: str,
    task_id: str,
) -> threading.Thread | None:
    if pipe is None:
        return None

    def capture() -> None:
        try:
            for line in pipe:
                message = line.rstrip("\n")
                if not message:
                    continue
                if stream_name != "stdout":
                    message = f"[{stream_name}] {message}"
                record = {
                    "timestamp": datetime.now(timezone.utc).isoformat(),
                    "job": job,
                    "job_step": step,
                    "job_task": task_id,
                    "message": message,
                }
                with log_lock:
                    with log_path.open("a", encoding="utf-8") as log_file:
                        log_file.write(json.dumps(record) + "\n")
                if otel_logger is not None:
                    otel_logger.emit(message, stream_name)
        finally:
            pipe.close()

    thread = threading.Thread(target=capture, name=f"jobs-log-capture-{task_id}-{stream_name}", daemon=True)
    thread.start()
    return thread


def create_otel_logger(
    *,
    env: dict[str, str],
    workspace: str,
    job: str,
    attempt_id: str,
    step: str,
    task_id: str,
) -> SubprocessOtelLogger | None:
    endpoint = env.get(NHX_JOB_LAUNCHER_OTLP_LOGS_ENDPOINT_ENVVAR)
    if not endpoint:
        return None

    resource = Resource.create(
        {
            "workspace": workspace,
            "job": job,
            "job_attempt": attempt_id,
            "job_step": step,
            "job_task": task_id,
        }
    )
    logger_provider = LoggerProvider(resource=resource)
    logger_provider.add_log_record_processor(
        BatchLogRecordProcessor(_build_otlp_log_exporter(env, endpoint), **_batch_processor_kwargs(env))
    )
    logger.info("Created local OTEL logger", extra={"endpoint": endpoint, "job": job, "step": step})
    return SubprocessOtelLogger(logger_provider.get_logger("nhx.jobs.subprocess"), logger_provider)


def _batch_processor_kwargs(env: dict[str, str]) -> dict[str, int]:
    """Batch processor tuning, resolved per setting.

    Precedence for each setting: a valid ``NHX_JOB_LOG_EXPORT_*`` override from the job env, then an explicit
    ``OTEL_BLRP_*`` value in the controller environment (left out of the kwargs so the SDK reads it), then
    our low-file-count default. An explicitly configured queue size is never replaced, so a batch size that
    would not fit in it is reduced to the queue size.
    """
    kwargs: dict[str, int] = {}

    nhx_interval = _positive_int_env(env, NHX_JOB_LOG_EXPORT_INTERVAL_MS_ENVVAR, 0)
    if nhx_interval:
        kwargs["schedule_delay_millis"] = nhx_interval
    elif _explicit_otel_int(OTEL_BLRP_SCHEDULE_DELAY) is None:
        kwargs["schedule_delay_millis"] = DEFAULT_LOG_EXPORT_INTERVAL_MS

    otel_batch = _explicit_otel_int(OTEL_BLRP_MAX_EXPORT_BATCH_SIZE)
    otel_queue = _explicit_otel_int(OTEL_BLRP_MAX_QUEUE_SIZE)
    nhx_batch = _positive_int_env(env, NHX_JOB_LOG_EXPORT_MAX_BATCH_SIZE_ENVVAR, 0)
    batch: int | None
    if nhx_batch:
        batch = min(nhx_batch, MAX_LOG_EXPORT_MAX_BATCH_SIZE)
    elif otel_batch is None:
        batch = DEFAULT_LOG_EXPORT_MAX_BATCH_SIZE
    else:
        batch = None
    if batch is not None:
        if otel_queue is not None:
            batch = min(batch, otel_queue)
        kwargs["max_export_batch_size"] = batch

    if otel_queue is None:
        # Queue must be >= batch size; leave headroom for bursts between less frequent exports.
        effective_batch = batch or otel_batch or DEFAULT_LOG_EXPORT_MAX_BATCH_SIZE
        kwargs["max_queue_size"] = max(effective_batch * 4, DEFAULT_LOG_EXPORT_MAX_BATCH_SIZE)
    return kwargs


def _explicit_otel_int(name: str) -> int | None:
    """A positive integer OTEL_BLRP_* value from the controller environment, or None if unset or invalid."""
    raw = os.environ.get(name, "").strip()
    try:
        value = int(raw)
    except ValueError:
        return None
    return value if value > 0 else None


def _positive_int_env(env: dict[str, str], key: str, default: int) -> int:
    raw = env.get(key, "").strip()
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError:
        value = 0
    if value <= 0:
        logger.warning("Ignoring invalid log export setting", extra={"env": key, "value": raw})
        return default
    return value


def _build_otlp_log_exporter(env: dict[str, str], endpoint: str) -> OTLPLogExporter:
    transport = env.get(NHX_JOB_LAUNCHER_OTLP_LOGS_TRANSPORT_ENVVAR, "tcp")
    # Neither HTTP client strips principal headers on redirects. Only send to the configured Files endpoint.
    if transport == "tcp":
        session = _OTLPLogSession()
        session.max_redirects = 0
    elif transport == "uds":
        socket_path = env.get(NHX_JOB_LAUNCHER_OTLP_LOGS_SOCKET_PATH_ENVVAR)
        if not socket_path:
            raise ValueError(f"{NHX_JOB_LAUNCHER_OTLP_LOGS_SOCKET_PATH_ENVVAR} is required for UDS OTLP logs")
        session = _UnixSocketOTLPSession(socket_path)
    else:
        raise ValueError(f"unsupported OTLP logs transport: {transport!r}")
    session.token_provider = _otlp_log_token_provider(env)
    if session.token_provider is None:
        headers = Principal(id="service:jobs").get_headers()
    else:
        if transport == "tcp":
            require_authorization_header_endpoint(parse_platform_endpoint(endpoint), purpose="subprocess log export")
        # The SDK loads ambient OTLP headers if passed an empty mapping. The session supplies auth instead.
        headers = {"Content-Type": "application/x-protobuf"}
    return OTLPLogExporter(endpoint=endpoint, headers=headers, session=session)


def _otlp_log_token_provider(env: dict[str, str]) -> TokenProvider | None:
    if subject_token_file := env.get(WORKLOAD_IDENTITY_TOKEN_FILE_ENVVAR):
        base_url = env.get("NHX_AUTH_URL") or env.get("NHX_BASE_URL")
        if not base_url:
            raise ValueError(
                f"NHX_AUTH_URL or NHX_BASE_URL is required when {WORKLOAD_IDENTITY_TOKEN_FILE_ENVVAR} is set"
            )
        return resolve_workload_exchange_provider(base_url=base_url, subject_token_file=Path(subject_token_file))

    config = get_auth_config()
    if config.enabled and config.oidc.workload is not None:
        # The controller reports logs as itself, never as the child or on behalf of the submitter.
        return ServiceWorkloadAccessTokenProvider(config, "jobs")
    return None


def _principal_from_env(env: dict[str, str]) -> Principal | None:
    principal_json = env.get(NHX_PRINCIPAL_ENVVAR, "")
    if not principal_json:
        return None
    try:
        return Principal.model_validate_json(principal_json)
    except Exception:
        return None


def _fetch_secret(
    *,
    api_base_url: str,
    principal: Principal | None,
    access_token: str | None,
    workspace: str,
    secret_name: str,
    secret_id: str | None,
) -> str:
    request = Request(
        url=f"{api_base_url}/apis/secrets/v2/workspaces/{quote(workspace, safe='')}/secrets/{quote(secret_name, safe='')}/access",
        method="GET",
    )
    for name, value in _secret_request_headers(principal, access_token=access_token).items():
        request.add_header(name, value)

    try:
        with urlopen(request, timeout=10) as response:
            try:
                body = response.read()
            except (OSError, HTTPException, ValueError):
                # Without the cause: it can quote the response, and the scheduler stores the traceback.
                raise RuntimeError(
                    f"failed to fetch secret {workspace}/{secret_name}: failed to read the access response"
                ) from None
    except HTTPError as exc:
        raise RuntimeError(f"failed to fetch secret {workspace}/{secret_name}: status code {exc.code}") from exc
    except URLError as exc:
        raise RuntimeError(f"failed to fetch secret {workspace}/{secret_name}: {exc.reason}") from exc

    try:
        secret = _SecretAccess.model_validate(json.loads(body.decode("utf-8")))
    except (ValueError, ValidationError):
        # Without the cause: it can quote the response, and the scheduler stores the traceback.
        raise RuntimeError(f"failed to fetch secret {workspace}/{secret_name}: malformed access response") from None
    # An empty binding (the default NGC key) matches only an explicit null ID.
    if secret.id != secret_id:
        raise RuntimeError(
            f"secret {workspace}/{secret_name} was replaced after the job was submitted: it no longer has the ID the "
            "job was authorized with. Resubmit the job to use the new Secret."
        )
    return secret.value


def _validate_http_url(url: str, field_name: str) -> None:
    parsed = urlparse(url)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        raise ValueError(f"{field_name} must be an absolute http or https URL")


def _secret_request_headers(principal: Principal | None, *, access_token: str | None = None) -> dict[str, str]:
    if access_token:
        return {"Authorization": f"Bearer {access_token}"}

    if token := _mint_secret_fetch_access_token(principal):
        return {"Authorization": f"Bearer {token}"}

    if principal is None or not principal.id:
        return Principal(id="service:jobs", authz_aliases=["service:jobs"]).get_headers()
    effective_principal = principal.effective_principal
    service_principal = Principal(
        id="service:jobs",
        authz_aliases=["service:jobs"],
        on_behalf_of=effective_principal.id,
        on_behalf_of_email=effective_principal.email,
        on_behalf_of_groups=effective_principal.groups,
        on_behalf_of_account_id=effective_principal.account_id,
        on_behalf_of_authz_aliases=effective_principal.authz_aliases,
    )
    return service_principal.get_headers()
