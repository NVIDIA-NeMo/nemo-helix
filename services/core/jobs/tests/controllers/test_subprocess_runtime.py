# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import http.client
import json
import re
import threading
import traceback
from email.message import Message
from io import StringIO
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import ANY, MagicMock, patch
from urllib.error import HTTPError

import httpx
import pytest
import requests
from nemo_helix_plugin.auth import ServiceAttributes
from nemo_helix_plugin.client.constants import WORKLOAD_IDENTITY_TOKEN_FILE_ENVVAR
from nhx.common.auth import Principal
from nhx.common.auth.models import NHX_PRINCIPAL_ENVVAR
from nhx.common.jobs.constants import NEMO_JOB_SECRETS_ENVVAR
from nhx.core.jobs.controllers.backends.subprocess_runtime import (
    DEFAULT_LOG_EXPORT_INTERVAL_MS,
    DEFAULT_LOG_EXPORT_MAX_BATCH_SIZE,
    MAX_LOG_EXPORT_MAX_BATCH_SIZE,
    NHX_JOB_LAUNCHER_OTLP_LOGS_SOCKET_PATH_ENVVAR,
    NHX_JOB_LAUNCHER_OTLP_LOGS_TRANSPORT_ENVVAR,
    NHX_JOB_LOG_EXPORT_INTERVAL_MS_ENVVAR,
    NHX_JOB_LOG_EXPORT_MAX_BATCH_SIZE_ENVVAR,
    SubprocessOtelLogger,
    _build_otlp_log_exporter,
    _UnixSocketOTLPSession,
    create_otel_logger,
    inject_secret_env_vars,
    inject_subprocess_task_auth,
    parse_secret_references,
    refresh_subprocess_task_auth,
    start_log_capture,
    task_access_token_refresh_interval,
    write_task_access_token,
)
from opentelemetry.sdk._logs.export import BatchLogRecordProcessor, LogRecordExportResult

# The Go jobs-launcher runs the same cases, so the two parsers accept and reject the same inputs.
_PARSER_CASES = json.loads(
    (Path(__file__).resolve().parents[2] / "jobs-launcher" / "cmd" / "testdata" / "secret_references.json").read_text(
        encoding="utf-8"
    )
)["cases"]


@pytest.mark.parametrize("case", _PARSER_CASES, ids=[case["name"] for case in _PARSER_CASES])
def test_parse_secret_references(case: dict[str, Any]) -> None:
    if "error" in case:
        with pytest.raises(ValueError, match=re.escape(case["error"])):
            parse_secret_references(case["input"])
        return

    references = parse_secret_references(case["input"])

    assert [
        {"env": ref.env_var_name, "workspace": ref.workspace, "name": ref.secret_name, "id": ref.secret_id}
        for ref in references
    ] == case["expected"]


def test_inject_secret_env_vars():
    principal = Principal(
        id="creator@example.com",
        account_id="account-creator",
        authz_aliases=["legacy-creator", "creator@example.com"],
    )
    env = {
        NEMO_JOB_SECRETS_ENVVAR: "HF_TOKEN=default/hf-token#secret-1",
        NHX_PRINCIPAL_ENVVAR: principal.model_dump_json(exclude_none=True),
        "NHX_SECRETS_URL": "http://secrets.example",
    }

    response = MagicMock()
    response.read.return_value = json.dumps({"id": "secret-1", "value": "secret-value"}).encode("utf-8")
    response.__enter__.return_value = response
    response.__exit__.return_value = None

    auth_config = SimpleNamespace(enabled=True, oidc=SimpleNamespace(workload=None))
    with (
        patch("nhx.core.jobs.controllers.backends.subprocess_runtime.get_auth_config", return_value=auth_config),
        patch("nhx.core.jobs.controllers.backends.subprocess_runtime.urlopen", return_value=response) as mock_urlopen,
    ):
        updated_env = inject_secret_env_vars(env.copy(), principal=principal)

    assert updated_env["HF_TOKEN"] == "secret-value"
    request = mock_urlopen.call_args.args[0]
    assert request.full_url == "http://secrets.example/apis/secrets/v2/workspaces/default/secrets/hf-token/access"
    assert request.get_header("X-nhx-principal-id") == "service:jobs"
    assert request.get_header("X-nhx-actor-aliases") == "service:jobs"
    assert request.get_header("X-nhx-principal-on-behalf-of") == "creator@example.com"
    assert request.get_header("X-nhx-subject-account-id") == "account-creator"
    assert request.get_header("X-nhx-subject-aliases") == "legacy-creator,creator@example.com"


def test_controller_secret_fetch_and_child_get_distinct_tokens(tmp_path):
    token_file = tmp_path / "config" / ".nhx-access-token"
    principal = Principal(
        id="creator@example.com",
        account_id="account-creator",
        authz_aliases=["creator@example.com"],
    )
    env = {
        NEMO_JOB_SECRETS_ENVVAR: "HF_TOKEN=default/hf-token#secret-1",
        NHX_PRINCIPAL_ENVVAR: principal.model_dump_json(exclude_none=True),
        "NHX_SECRETS_URL": "http://secrets.example",
    }
    auth_config = SimpleNamespace(enabled=True, oidc=SimpleNamespace(workload=object()))
    response = MagicMock()
    response.read.return_value = json.dumps({"id": "secret-1", "value": "secret-value"}).encode("utf-8")
    response.__enter__.return_value = response
    response.__exit__.return_value = None

    grant: ServiceAttributes = {"evals": {"build": "b-1"}}

    with (
        patch("nhx.core.jobs.controllers.backends.subprocess_runtime.get_auth_config", return_value=auth_config),
        patch(
            "nhx.core.jobs.controllers.backends.subprocess_runtime.ServiceWorkloadAccessTokenProvider"
        ) as provider_cls,
        patch(
            "nhx.core.jobs.controllers.backends.subprocess_runtime.issue_subprocess_job_access_token",
            return_value="child-workload-token",
        ) as issue_child_token,
        patch("nhx.core.jobs.controllers.backends.subprocess_runtime.urlopen", return_value=response) as mock_urlopen,
    ):
        provider_cls.return_value.get_access_token.return_value = "jobs-workload-token"
        # Production order (SubprocessBackend._prepare_runtime): secrets first, then the child's token file.
        updated_env = inject_secret_env_vars(env, principal=principal)
        inject_subprocess_task_auth(
            updated_env, token_file, grant, task_id="task-123", job_id="job-id", attempt_id="att-2"
        )

    assert updated_env["HF_TOKEN"] == "secret-value"
    assert "NHX_ACCESS_TOKEN" not in updated_env
    assert updated_env["NHX_ACCESS_TOKEN_FILE"] == str(token_file)
    assert token_file.read_text(encoding="utf-8") == "child-workload-token"
    assert token_file.stat().st_mode & 0o777 == 0o600
    # Only the child's own token carries the grant; the controller's secret fetch never does.
    issue_child_token.assert_called_once_with(
        auth_config,
        task_id="task-123",
        submitter=principal,
        job_id="job-id",
        attempt_id="att-2",
        service_attributes=grant,
    )
    provider_cls.assert_called_once_with(auth_config, "jobs", principal)
    request = mock_urlopen.call_args.args[0]
    assert request.get_header("Authorization") == "Bearer jobs-workload-token"
    assert request.get_header("X-nhx-principal-id") is None
    assert request.get_header("X-nhx-principal-on-behalf-of") is None


@pytest.mark.parametrize("workload_exchange", [False, True], ids=["trusted-headers", "workload-exchange"])
@pytest.mark.parametrize("creator_id", [None, "", "service:other"])
def test_secret_fetch_requires_creator_before_credentials(workload_exchange, creator_id, tmp_path):
    token_file = tmp_path / "child-token"
    token_file.write_text("must-not-be-forwarded")
    env = {
        NEMO_JOB_SECRETS_ENVVAR: "HF_TOKEN=default/hf-token#secret-1",
        "NHX_SECRETS_URL": "http://secrets.example",
        NHX_PRINCIPAL_ENVVAR: '{"id": "env-creator-must-not-be-used"}',
        "NHX_ACCESS_TOKEN_FILE": str(token_file),
    }
    auth_config = SimpleNamespace(enabled=True, oidc=SimpleNamespace(workload=object() if workload_exchange else None))
    creator = Principal(id=creator_id) if creator_id is not None else None

    with (
        patch("nhx.core.jobs.controllers.backends.subprocess_runtime.get_auth_config", return_value=auth_config),
        patch("nhx.core.jobs.controllers.backends.subprocess_runtime.ServiceWorkloadAccessTokenProvider") as provider,
        patch("nhx.core.jobs.controllers.backends.subprocess_runtime.urlopen") as urlopen,
        pytest.raises(RuntimeError, match="requires a captured user or service-account creator"),
    ):
        inject_secret_env_vars(env, principal=creator)

    provider.assert_not_called()
    urlopen.assert_not_called()
    assert "HF_TOKEN" not in env


@pytest.mark.parametrize("workload_exchange", [False, True], ids=["trusted-headers", "workload-exchange"])
def test_secret_fetch_rechecks_access_on_retry(workload_exchange):
    principal = Principal(
        id="service:submitter",
        on_behalf_of="service-account:creator",
        on_behalf_of_account_id="account-creator",
        on_behalf_of_groups=["readers"],
    )
    env = {
        NEMO_JOB_SECRETS_ENVVAR: "HF_TOKEN=default/hf-token#secret-1",
        "NHX_SECRETS_URL": "http://secrets.example",
    }
    auth_config = SimpleNamespace(enabled=True, oidc=SimpleNamespace(workload=object() if workload_exchange else None))
    response = _access_response({"id": "secret-1", "value": "synthetic-value"})
    denied = HTTPError("http://secrets.example", 403, "Forbidden", Message(), None)
    with (
        patch("nhx.core.jobs.controllers.backends.subprocess_runtime.get_auth_config", return_value=auth_config),
        patch("nhx.core.jobs.controllers.backends.subprocess_runtime.ServiceWorkloadAccessTokenProvider") as provider,
        patch(
            "nhx.core.jobs.controllers.backends.subprocess_runtime.urlopen", side_effect=[response, denied]
        ) as urlopen,
    ):
        provider.return_value.get_access_token.return_value = "synthetic-service-token"
        assert inject_secret_env_vars(env.copy(), principal=principal)["HF_TOKEN"] == "synthetic-value"
        with pytest.raises(RuntimeError, match="status code 403"):
            inject_secret_env_vars(env, principal=principal)

    assert "HF_TOKEN" not in env
    assert urlopen.call_count == 2
    for call in urlopen.call_args_list:
        request = call.args[0]
        if workload_exchange:
            assert request.get_header("Authorization") == "Bearer synthetic-service-token"
            assert request.get_header("X-nhx-principal-id") is None
        else:
            assert request.get_header("X-nhx-principal-id") == "service:jobs"
            assert request.get_header("X-nhx-principal-on-behalf-of") == "service-account:creator"
            assert request.get_header("X-nhx-principal-on-behalf-of-groups") == "readers"
    if workload_exchange:
        assert provider.call_count == 2
        assert all(
            call.args == (auth_config, "jobs", principal.effective_principal) for call in provider.call_args_list
        )
    else:
        provider.assert_not_called()


def test_job_without_secret_references_does_not_need_creator():
    env = {"EXAMPLE": "ordinary-value"}
    with patch("nhx.core.jobs.controllers.backends.subprocess_runtime.get_auth_config") as get_auth_config:
        assert inject_secret_env_vars(env, principal=None) == env
    get_auth_config.assert_not_called()


@pytest.mark.parametrize(
    ("auth_config", "principal_json"),
    [
        pytest.param(SimpleNamespace(enabled=False, oidc=SimpleNamespace(workload=None)), None, id="auth-disabled"),
        pytest.param(SimpleNamespace(enabled=True, oidc=SimpleNamespace(workload=object())), None, id="no-principal"),
        pytest.param(
            SimpleNamespace(enabled=True, oidc=SimpleNamespace(workload=object())), "{not json", id="bad-principal"
        ),
        pytest.param(
            SimpleNamespace(enabled=True, oidc=SimpleNamespace(workload=object())),
            '{"id": ""}',
            id="empty-principal-id",
        ),
    ],
)
def test_inject_subprocess_task_auth_withholds_token_without_delegable_principal(auth_config, principal_json, tmp_path):
    token_file = tmp_path / ".nhx-access-token"
    env = {"NHX_ACCESS_TOKEN": "stale", "NHX_ACCESS_TOKEN_FILE": "/stale"}
    if principal_json is not None:
        env[NHX_PRINCIPAL_ENVVAR] = principal_json

    with (
        patch("nhx.core.jobs.controllers.backends.subprocess_runtime.get_auth_config", return_value=auth_config),
        patch(
            "nhx.core.jobs.controllers.backends.subprocess_runtime.issue_subprocess_job_access_token"
        ) as issue_child_token,
    ):
        inject_subprocess_task_auth(env, token_file, {}, task_id="task-123", job_id=None, attempt_id=None)

    issue_child_token.assert_not_called()
    assert "NHX_ACCESS_TOKEN" not in env
    assert "NHX_ACCESS_TOKEN_FILE" not in env
    assert not token_file.exists()


def test_write_task_access_token_does_not_follow_a_pre_planted_temp_link(tmp_path):
    token_file = tmp_path / ".nhx-access-token"
    victim = tmp_path / "victim"
    victim.write_text("keep", encoding="utf-8")
    (tmp_path / ".nhx-access-token.tmp").symlink_to(victim)

    write_task_access_token(token_file, "new-token")

    assert victim.read_text(encoding="utf-8") == "keep"
    assert token_file.read_text(encoding="utf-8") == "new-token"
    assert token_file.stat().st_mode & 0o777 == 0o600


def test_refresh_subprocess_task_auth_rotates_token_file(tmp_path):
    token_file = tmp_path / ".nhx-access-token"
    grant: ServiceAttributes = {"evals": {"build": "b-1"}}
    token_file.write_text("old-token", encoding="utf-8")
    env = {NHX_PRINCIPAL_ENVVAR: Principal(id="creator@example.com").model_dump_json(exclude_none=True)}
    auth_config = SimpleNamespace(enabled=True, oidc=SimpleNamespace(workload=object()))

    with (
        patch("nhx.core.jobs.controllers.backends.subprocess_runtime.get_auth_config", return_value=auth_config),
        patch(
            "nhx.core.jobs.controllers.backends.subprocess_runtime.issue_subprocess_job_access_token",
            return_value="new-token",
        ) as issue_child_token,
    ):
        assert (
            refresh_subprocess_task_auth(
                env, token_file, grant, task_id="task-123", job_id="job-id", attempt_id="att-2"
            )
            is True
        )

    # Every refresh signs the same grant, Job and attempt snapshot.
    issue_child_token.assert_called_once_with(
        auth_config,
        task_id="task-123",
        submitter=Principal(id="creator@example.com"),
        job_id="job-id",
        attempt_id="att-2",
        service_attributes=grant,
    )

    assert token_file.read_text(encoding="utf-8") == "new-token"


def test_refresh_subprocess_task_auth_reports_when_nothing_could_be_minted(tmp_path):
    token_file = tmp_path / ".nhx-access-token"
    auth_config = SimpleNamespace(enabled=False, oidc=SimpleNamespace(workload=None))
    env = {NHX_PRINCIPAL_ENVVAR: Principal(id="creator@example.com").model_dump_json(exclude_none=True)}

    with patch("nhx.core.jobs.controllers.backends.subprocess_runtime.get_auth_config", return_value=auth_config):
        assert (
            refresh_subprocess_task_auth(env, token_file, {}, task_id="task-123", job_id=None, attempt_id=None) is False
        )

    assert not token_file.exists()


def test_task_access_token_refresh_interval_is_half_the_token_ttl():
    workload = SimpleNamespace(token_ttl_seconds=300)
    auth_config = SimpleNamespace(enabled=True, oidc=SimpleNamespace(workload=workload))

    with patch("nhx.core.jobs.controllers.backends.subprocess_runtime.get_auth_config", return_value=auth_config):
        assert task_access_token_refresh_interval() == 150


def test_inject_secret_env_vars_rejects_missing_value_field():
    env = {
        NEMO_JOB_SECRETS_ENVVAR: "HF_TOKEN=default/hf-token#secret-1",
        "NHX_SECRETS_URL": "http://secrets.example",
    }
    response = MagicMock()
    response.read.return_value = json.dumps({"data": "secret-value"}).encode("utf-8")
    response.__enter__.return_value = response
    response.__exit__.return_value = None

    with patch("nhx.core.jobs.controllers.backends.subprocess_runtime.urlopen", return_value=response):
        with pytest.raises(RuntimeError, match="malformed access response"):
            inject_secret_env_vars(env.copy(), principal=None)


def _access_response(payload: dict[str, object]) -> MagicMock:
    response = MagicMock()
    response.read.return_value = json.dumps(payload).encode("utf-8")
    response.__enter__.return_value = response
    response.__exit__.return_value = None
    return response


def _inject(secrets_env: str, payload: dict[str, object]) -> dict[str, str]:
    env = {NEMO_JOB_SECRETS_ENVVAR: secrets_env, "NHX_SECRETS_URL": "http://secrets.example"}
    auth_config = SimpleNamespace(enabled=False, oidc=SimpleNamespace(workload=None))
    with (
        patch("nhx.core.jobs.controllers.backends.subprocess_runtime.get_auth_config", return_value=auth_config),
        patch("nhx.core.jobs.controllers.backends.subprocess_runtime.urlopen", return_value=_access_response(payload)),
    ):
        return inject_secret_env_vars(env, principal=None)


def test_inject_secret_env_vars_refuses_a_secret_recreated_after_submission():
    with pytest.raises(
        RuntimeError, match="default/hf-token was replaced after the job was submitted.*Resubmit the job"
    ):
        _inject("HF_TOKEN=default/hf-token#secret-1", {"id": "secret-2", "value": "attacker-value"})


def test_inject_secret_env_vars_injects_a_rotated_value_of_the_same_secret():
    env = _inject("HF_TOKEN=default/hf-token#secret-1", {"id": "secret-1", "value": "rotated-value"})

    assert env["HF_TOKEN"] == "rotated-value"


def test_inject_secret_env_vars_injects_the_env_backed_default_ngc_key_by_name():
    env = _inject("NGC_API_KEY=system/ngc-api-key#", {"id": None, "value": "ngc-value"})

    assert env["NGC_API_KEY"] == "ngc-value"


@pytest.mark.parametrize(
    "secrets_env",
    ["HF_TOKEN=default/hf-token#secret-1", "NGC_API_KEY=system/ngc-api-key#"],
    ids=["bound", "empty-binding"],
)
def test_inject_secret_env_vars_refuses_a_response_without_an_id(secrets_env: str):
    """Only an explicit null matches the empty binding, so a response that omits the ID is refused for any Secret."""
    with pytest.raises(RuntimeError, match="malformed access response"):
        _inject(secrets_env, {"value": "secret-value"})


@pytest.mark.parametrize("returned_id", ["", "secret-1"])
def test_inject_secret_env_vars_empty_binding_refuses_anything_but_a_null_id(returned_id: str):
    with pytest.raises(RuntimeError, match="was replaced after the job was submitted"):
        _inject("NGC_API_KEY=system/ngc-api-key#", {"id": returned_id, "value": "secret-value"})


def test_inject_secret_env_vars_refuses_a_null_value():
    with pytest.raises(RuntimeError, match="malformed access response"):
        _inject("HF_TOKEN=default/hf-token#secret-1", {"id": "secret-1", "value": None})


def _inject_with_raw_body(body: bytes) -> dict[str, str]:
    env = {NEMO_JOB_SECRETS_ENVVAR: "HF_TOKEN=default/hf-token#secret-1", "NHX_SECRETS_URL": "http://secrets.example"}
    response = MagicMock()
    response.read.return_value = body
    response.__enter__.return_value = response
    response.__exit__.return_value = None
    auth_config = SimpleNamespace(enabled=False, oidc=SimpleNamespace(workload=None))
    with (
        patch("nhx.core.jobs.controllers.backends.subprocess_runtime.get_auth_config", return_value=auth_config),
        patch("nhx.core.jobs.controllers.backends.subprocess_runtime.urlopen", return_value=response),
    ):
        inject_secret_env_vars(env, principal=None)
    return env


def test_inject_secret_env_vars_refuses_a_non_ascii_id():
    """Recorded IDs are ASCII, so a non-ASCII ID can never match."""
    with pytest.raises(RuntimeError, match="was replaced after the job was submitted"):
        _inject_with_raw_body(rb'{"id": "secret-1\u00e9\ud800", "value": "v"}')


@pytest.mark.parametrize(
    "error",
    [
        ValueError("invalid literal for int() with base 16: b'CREDENTIAL-MARKER'"),
        http.client.IncompleteRead(b"CREDENTIAL-MARKER"),
        OSError("CREDENTIAL-MARKER"),
    ],
    ids=["chunk_size", "incomplete_read", "socket"],
)
def test_inject_secret_env_vars_keeps_a_body_read_error_out_of_its_error(error: Exception):
    """A read error can quote what the server sent, such as a malformed chunk line; the scheduler stores the traceback."""
    env = {NEMO_JOB_SECRETS_ENVVAR: "HF_TOKEN=default/hf-token#secret-1", "NHX_SECRETS_URL": "http://secrets.example"}
    response = MagicMock()
    response.read.side_effect = error
    response.__enter__.return_value = response
    response.__exit__.return_value = None
    auth_config = SimpleNamespace(enabled=False, oidc=SimpleNamespace(workload=None))
    with (
        patch("nhx.core.jobs.controllers.backends.subprocess_runtime.get_auth_config", return_value=auth_config),
        patch("nhx.core.jobs.controllers.backends.subprocess_runtime.urlopen", return_value=response),
        pytest.raises(RuntimeError) as caught,
    ):
        inject_secret_env_vars(env, principal=None)

    assert "CREDENTIAL-MARKER" not in "".join(traceback.format_exception(caught.value))


def test_inject_secret_env_vars_ignores_case_variant_keys_beside_the_exact_ones():
    env = _inject("HF_TOKEN=default/hf-token#secret-1", {"id": "secret-1", "ID": "other", "Value": "x", "value": "v"})

    assert env["HF_TOKEN"] == "v"


def test_inject_secret_env_vars_refuses_a_non_string_id():
    with pytest.raises(RuntimeError, match="malformed access response"):
        _inject("HF_TOKEN=default/hf-token#5", {"id": 5, "value": "secret-value"})


def test_inject_secret_env_vars_keeps_a_malformed_response_out_of_the_error():
    """The scheduler logs and stores the whole traceback, so the error must not carry the response's content."""
    marker = "synthetic-credential-4f1c"
    with pytest.raises(RuntimeError, match="malformed access response") as excinfo:
        _inject("HF_TOKEN=default/hf-token#secret-1", {"id": "secret-1", "value": [marker]})

    assert marker not in "".join(traceback.format_exception(excinfo.value))


def test_inject_secret_env_vars_rejects_non_http_secrets_url():
    env = {
        NEMO_JOB_SECRETS_ENVVAR: "HF_TOKEN=default/hf-token#secret-1",
        "NHX_SECRETS_URL": "file:///tmp/secrets",
    }

    with pytest.raises(ValueError, match="absolute http or https URL"):
        inject_secret_env_vars(env, principal=None)


def test_start_log_capture_writes_file_and_streams_to_otel(tmp_path):
    pipe = StringIO("hello\nproblem\n")
    log_path = tmp_path / "task.log.jsonl"
    mock_otel_logger = MagicMock()
    mock_provider = MagicMock()

    thread = start_log_capture(
        pipe,
        log_path=log_path,
        log_lock=threading.Lock(),
        otel_logger=SubprocessOtelLogger(mock_otel_logger, mock_provider),
        stream_name="stderr",
        job="job-1",
        step="step-1",
        task_id="task-1",
    )

    assert thread is not None
    thread.join(timeout=2)
    assert "[stderr] hello" in log_path.read_text(encoding="utf-8")
    assert mock_otel_logger.emit.call_count == 2
    assert mock_otel_logger.emit.call_args.kwargs["body"] == "[stderr] problem"
    assert mock_otel_logger.emit.call_args.kwargs["severity_text"] == "ERROR"
    assert mock_otel_logger.emit.call_args.kwargs["attributes"] == {"stream": "stderr"}


def test_local_otel_logger_close_flushes_and_shuts_down():
    mock_otel_logger = MagicMock()
    mock_provider = MagicMock()
    otel_logger = SubprocessOtelLogger(mock_otel_logger, mock_provider)

    otel_logger.emit("hello", "stdout")
    otel_logger.close()

    mock_otel_logger.emit.assert_called_once()
    mock_provider.force_flush.assert_called_once()
    mock_provider.shutdown.assert_called_once()


def test_build_otlp_log_exporter_uses_service_principal_for_tcp():
    with patch("nhx.core.jobs.controllers.backends.subprocess_runtime.OTLPLogExporter") as exporter:
        result = _build_otlp_log_exporter({}, "http://files.example/otlp/v1/logs")

    assert result is exporter.return_value
    exporter.assert_called_once_with(
        endpoint="http://files.example/otlp/v1/logs",
        headers={"X-NHX-Principal-Id": "service:jobs"},
        session=ANY,
    )
    assert exporter.call_args.kwargs["session"].max_redirects == 0


def test_build_otlp_log_exporter_uses_workload_identity_headers_when_configured(tmp_path):
    subject_token_file = tmp_path / "subject.jwt"
    subject_token_file.write_text("subject-token", encoding="utf-8")
    env = {
        WORKLOAD_IDENTITY_TOKEN_FILE_ENVVAR: str(subject_token_file),
        "NHX_AUTH_URL": "http://auth.example",
        "NHX_BASE_URL": "http://base.example",
    }
    provider = MagicMock()
    provider.get_access_token.return_value = "access-token"

    endpoint = "https://files.example/otlp/v1/logs"
    with patch(
        "nhx.core.jobs.controllers.backends.subprocess_runtime.resolve_workload_exchange_provider",
        return_value=provider,
    ) as resolve_provider:
        exporter = _build_otlp_log_exporter(env, endpoint)
        try:
            with _capture_log_request(exporter, endpoint) as send:
                assert exporter.export([]) == LogRecordExportResult.SUCCESS
        finally:
            exporter.shutdown()

    resolve_provider.assert_called_once_with(base_url="http://auth.example", subject_token_file=subject_token_file)
    provider.get_access_token.assert_called_once_with()
    assert send.call_args.args[0].headers["Authorization"] == "Bearer access-token"


def _capture_log_request(exporter, endpoint):
    session = exporter._client._transport._session
    if isinstance(session, _UnixSocketOTLPSession):
        return patch.object(session._client._transport, "handle_request", return_value=httpx.Response(200))
    response = requests.Response()
    response.status_code = 200
    return patch.object(session.get_adapter(endpoint), "send", return_value=response)


@pytest.mark.parametrize("transport", ["tcp", "uds"])
def test_otlp_export_uses_fresh_controller_bearer_without_subject_file(transport, monkeypatch):
    env = {
        NHX_JOB_LAUNCHER_OTLP_LOGS_TRANSPORT_ENVVAR: transport,
        NHX_JOB_LAUNCHER_OTLP_LOGS_SOCKET_PATH_ENVVAR: "/tmp/jobs.sock",
        NHX_PRINCIPAL_ENVVAR: Principal(id="submitter").model_dump_json(),
        "NHX_ACCESS_TOKEN_FILE": "/unused/task-token",
    }
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_LOGS_HEADERS", "X-NHX-Principal-Id=ambient")
    config = SimpleNamespace(enabled=True, oidc=SimpleNamespace(workload=object()))
    endpoint = "https://files.example/otlp/v1/logs" if transport == "tcp" else "http://nemo-helix.local/otlp/v1/logs"
    with (
        patch("nhx.core.jobs.controllers.backends.subprocess_runtime.get_auth_config", return_value=config),
        patch(
            "nhx.common.auth.workload_tokens.issue_service_workload_access_token", side_effect=["first", "next"]
        ) as mint,
    ):
        exporter = _build_otlp_log_exporter(env, endpoint)
        try:
            with _capture_log_request(exporter, endpoint) as send:
                for token in ("first", "next"):
                    assert exporter.export([]) == LogRecordExportResult.SUCCESS
                    mint.assert_called_with(config, service_name="jobs", on_behalf_of=None)
                    headers = send.call_args.args[0].headers
                    assert headers["Authorization"] == f"Bearer {token}"
                    assert "X-NHX-Principal-Id" not in headers
        finally:
            exporter.shutdown()


def test_controller_bearer_requires_safe_files_endpoint():
    config = SimpleNamespace(enabled=True, oidc=SimpleNamespace(workload=object()))
    with (
        patch("nhx.core.jobs.controllers.backends.subprocess_runtime.get_auth_config", return_value=config),
        pytest.raises(ValueError, match="cleartext remote"),
    ):
        _build_otlp_log_exporter({}, "http://files.example/otlp/v1/logs")


def test_build_otlp_log_exporter_uses_unix_socket_session_for_uds():
    env = {
        NHX_JOB_LAUNCHER_OTLP_LOGS_TRANSPORT_ENVVAR: "uds",
        NHX_JOB_LAUNCHER_OTLP_LOGS_SOCKET_PATH_ENVVAR: "/tmp/nemo-helix.sock",
    }

    with patch("nhx.core.jobs.controllers.backends.subprocess_runtime.OTLPLogExporter") as exporter:
        result = _build_otlp_log_exporter(env, "http://nemo-helix.local/otlp/v1/logs")

    assert result is exporter.return_value
    kwargs = exporter.call_args.kwargs
    assert kwargs["endpoint"] == "http://nemo-helix.local/otlp/v1/logs"
    assert kwargs["headers"] == {"X-NHX-Principal-Id": "service:jobs"}
    assert isinstance(kwargs["session"], _UnixSocketOTLPSession)
    kwargs["session"].close()


def test_build_otlp_log_exporter_rejects_uds_without_socket_path():
    with pytest.raises(ValueError, match=NHX_JOB_LAUNCHER_OTLP_LOGS_SOCKET_PATH_ENVVAR):
        _build_otlp_log_exporter(
            {NHX_JOB_LAUNCHER_OTLP_LOGS_TRANSPORT_ENVVAR: "uds"},
            "http://nemo-helix.local/otlp/v1/logs",
        )


def _create_logger_capturing_batch_kwargs(env: dict[str, str]) -> dict:
    env = {"NHX_JOB_LAUNCHER_OTLP_LOGS_ENDPOINT": "http://platform.example/v1/logs", **env}
    with (
        patch("nhx.core.jobs.controllers.backends.subprocess_runtime._build_otlp_log_exporter"),
        patch("nhx.core.jobs.controllers.backends.subprocess_runtime.BatchLogRecordProcessor") as processor,
    ):
        create_otel_logger(env=env, workspace="ws", job="job", attempt_id="a1", step="s", task_id="t")
    return processor.call_args.kwargs


def test_create_otel_logger_uses_low_file_count_batching_defaults():
    kwargs = _create_logger_capturing_batch_kwargs({})

    assert kwargs["schedule_delay_millis"] == DEFAULT_LOG_EXPORT_INTERVAL_MS
    assert kwargs["max_export_batch_size"] == DEFAULT_LOG_EXPORT_MAX_BATCH_SIZE
    assert kwargs["max_queue_size"] >= kwargs["max_export_batch_size"]
    # Guard against regressing to the OTEL SDK defaults (5s / 512 records), which create many tiny files.
    assert kwargs["schedule_delay_millis"] >= 5000


def test_create_otel_logger_batching_is_configurable_via_env():
    kwargs = _create_logger_capturing_batch_kwargs(
        {NHX_JOB_LOG_EXPORT_INTERVAL_MS_ENVVAR: "1500", NHX_JOB_LOG_EXPORT_MAX_BATCH_SIZE_ENVVAR: "100"}
    )

    assert kwargs["schedule_delay_millis"] == 1500
    assert kwargs["max_export_batch_size"] == 100
    assert kwargs["max_queue_size"] >= 100


def test_create_otel_logger_keeps_default_queue_floor_for_small_batches():
    kwargs = _create_logger_capturing_batch_kwargs({NHX_JOB_LOG_EXPORT_MAX_BATCH_SIZE_ENVVAR: "1"})

    assert kwargs["max_export_batch_size"] == 1
    assert kwargs["max_queue_size"] == DEFAULT_LOG_EXPORT_MAX_BATCH_SIZE


def test_create_otel_logger_clamps_oversized_batch_size_env():
    kwargs = _create_logger_capturing_batch_kwargs({NHX_JOB_LOG_EXPORT_MAX_BATCH_SIZE_ENVVAR: "1000000000"})

    assert kwargs["max_export_batch_size"] == MAX_LOG_EXPORT_MAX_BATCH_SIZE
    assert kwargs["max_queue_size"] == MAX_LOG_EXPORT_MAX_BATCH_SIZE * 4


@pytest.mark.parametrize("bad_value", ["abc", "0", "-5", "  "])
def test_create_otel_logger_ignores_invalid_batching_env(bad_value):
    kwargs = _create_logger_capturing_batch_kwargs(
        {NHX_JOB_LOG_EXPORT_INTERVAL_MS_ENVVAR: bad_value, NHX_JOB_LOG_EXPORT_MAX_BATCH_SIZE_ENVVAR: bad_value}
    )

    assert kwargs["schedule_delay_millis"] == DEFAULT_LOG_EXPORT_INTERVAL_MS
    assert kwargs["max_export_batch_size"] == DEFAULT_LOG_EXPORT_MAX_BATCH_SIZE


_BLRP_ENVVARS = ("OTEL_BLRP_SCHEDULE_DELAY", "OTEL_BLRP_MAX_EXPORT_BATCH_SIZE", "OTEL_BLRP_MAX_QUEUE_SIZE")


def _real_processor_settings(env: dict[str, str]) -> tuple[float, int, int]:
    """Build the logger with the real SDK processor and return (interval ms, batch size, queue size)."""
    created: list[BatchLogRecordProcessor] = []

    def _capture(*args, **kwargs):
        processor = BatchLogRecordProcessor(*args, **kwargs)
        created.append(processor)
        return processor

    env = {"NHX_JOB_LAUNCHER_OTLP_LOGS_ENDPOINT": "http://platform.example/v1/logs", **env}
    with (
        patch("nhx.core.jobs.controllers.backends.subprocess_runtime._build_otlp_log_exporter"),
        patch("nhx.core.jobs.controllers.backends.subprocess_runtime.BatchLogRecordProcessor", side_effect=_capture),
    ):
        otel_logger = create_otel_logger(env=env, workspace="ws", job="job", attempt_id="a1", step="s", task_id="t")
    assert otel_logger is not None
    try:
        batch_processor = created[0]._batch_processor
        return (
            batch_processor._schedule_delay_millis,
            batch_processor._max_export_batch_size,
            batch_processor._max_queue_size,
        )
    finally:
        otel_logger.close()


@pytest.mark.parametrize(
    ("otel_env", "nhx_env", "expected"),
    [
        # No overrides anywhere: our defaults.
        ({}, {}, (5000, 2048, 8192)),
        # Each OTEL_BLRP_* setting alone is honored; the others keep our defaults.
        ({"OTEL_BLRP_SCHEDULE_DELAY": "30000"}, {}, (30000, 2048, 8192)),
        ({"OTEL_BLRP_MAX_EXPORT_BATCH_SIZE": "4096"}, {}, (5000, 4096, 16384)),
        ({"OTEL_BLRP_MAX_QUEUE_SIZE": "16384"}, {}, (5000, 2048, 16384)),
        # All three together.
        (
            {
                "OTEL_BLRP_SCHEDULE_DELAY": "30000",
                "OTEL_BLRP_MAX_EXPORT_BATCH_SIZE": "4096",
                "OTEL_BLRP_MAX_QUEUE_SIZE": "16384",
            },
            {},
            (30000, 4096, 16384),
        ),
        # An NHX override wins for its own setting without suppressing the unrelated OTEL settings.
        (
            {"OTEL_BLRP_MAX_EXPORT_BATCH_SIZE": "4096", "OTEL_BLRP_MAX_QUEUE_SIZE": "16384"},
            {NHX_JOB_LOG_EXPORT_INTERVAL_MS_ENVVAR: "1500"},
            (1500, 4096, 16384),
        ),
        (
            {"OTEL_BLRP_SCHEDULE_DELAY": "30000", "OTEL_BLRP_MAX_QUEUE_SIZE": "1024"},
            {NHX_JOB_LOG_EXPORT_MAX_BATCH_SIZE_ENVVAR: "100"},
            (30000, 100, 1024),
        ),
        (
            {"OTEL_BLRP_SCHEDULE_DELAY": "30000", "OTEL_BLRP_MAX_EXPORT_BATCH_SIZE": "4096"},
            {NHX_JOB_LOG_EXPORT_MAX_BATCH_SIZE_ENVVAR: "100"},
            (30000, 100, 2048),
        ),
        # An explicitly configured queue is kept, and a batch that would not fit in it is reduced.
        ({"OTEL_BLRP_MAX_QUEUE_SIZE": "1024"}, {}, (5000, 1024, 1024)),
        ({"OTEL_BLRP_MAX_QUEUE_SIZE": "1024"}, {NHX_JOB_LOG_EXPORT_MAX_BATCH_SIZE_ENVVAR: "4096"}, (5000, 1024, 1024)),
        # Invalid OTEL values fall back to our defaults.
        ({"OTEL_BLRP_SCHEDULE_DELAY": "abc", "OTEL_BLRP_MAX_QUEUE_SIZE": "0"}, {}, (5000, 2048, 8192)),
    ],
)
def test_create_otel_logger_resolves_batching_per_setting_with_real_processor(monkeypatch, otel_env, nhx_env, expected):
    for name in _BLRP_ENVVARS:
        monkeypatch.delenv(name, raising=False)
    for name, value in otel_env.items():
        monkeypatch.setenv(name, value)

    assert _real_processor_settings(nhx_env) == expected


def test_create_otel_logger_honors_short_otel_schedule_delay(monkeypatch):
    """A controller-configured 20 ms OTEL_BLRP_SCHEDULE_DELAY must still export a lone record promptly."""
    for name in _BLRP_ENVVARS:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("OTEL_BLRP_SCHEDULE_DELAY", "20")
    exported = threading.Event()
    exporter = MagicMock()
    exporter.export.side_effect = lambda batch: exported.set() or MagicMock()

    env = {"NHX_JOB_LAUNCHER_OTLP_LOGS_ENDPOINT": "http://platform.example/v1/logs"}
    with patch("nhx.core.jobs.controllers.backends.subprocess_runtime._build_otlp_log_exporter", return_value=exporter):
        otel_logger = create_otel_logger(env=env, workspace="ws", job="job", attempt_id="a1", step="s", task_id="t")
    assert otel_logger is not None
    try:
        otel_logger.emit("one record", "stdout")
        assert exported.wait(timeout=2)
    finally:
        otel_logger.close()


def test_create_otel_logger_close_flushes_buffered_records_before_interval():
    """Records emitted well inside the export interval must still be exported on close."""
    exported: list[str] = []
    exporter = MagicMock()
    exporter.export.side_effect = lambda batch: exported.extend(r.log_record.body for r in batch) or MagicMock()

    env = {"NHX_JOB_LAUNCHER_OTLP_LOGS_ENDPOINT": "http://platform.example/v1/logs"}
    with patch("nhx.core.jobs.controllers.backends.subprocess_runtime._build_otlp_log_exporter", return_value=exporter):
        otel_logger = create_otel_logger(env=env, workspace="ws", job="job", attempt_id="a1", step="s", task_id="t")
    assert otel_logger is not None

    otel_logger.emit("tail line 1", "stdout")
    otel_logger.emit("tail line 2", "stdout")
    assert exported == []  # still buffered; the 5s interval has not elapsed

    otel_logger.close()

    assert exported == ["tail line 1", "tail line 2"]
