# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Tests for error handling in the CLI."""

from unittest.mock import MagicMock, Mock

import click
import httpx
import pytest
import typer
from nemo_helix_plugin.cli_error_handling import (
    InvalidSearchPatternError,
    _format_api_error,
    handle_exception,
)
from nemo_helix_plugin.client import errors as plugin_errors
from nemo_helix_plugin.client.errors import (
    AuthenticationError,
    BadRequestError,
    ConflictError,
    InternalServerError,
    NemoClientError,
    NemoHTTPError,
    NemoTransportError,
    NotFoundError,
    PermissionDeniedError,
    RateLimitError,
)
from pydantic import BaseModel, ConfigDict, ValidationError

DOCUMENTED_REMOTE_ERROR_EXIT_CODE = 3


def _http_error(
    error_class: type[NemoHTTPError],
    status_code: int,
    body: dict | None = None,
    *,
    method: str = "GET",
    url: str = "http://test/apis/test/v2/things",
) -> NemoHTTPError:
    """Build a typed-client HTTP error from a real response, as the client raises it."""
    request = httpx.Request(method, url)
    response = (
        httpx.Response(status_code, request=request, json=body)
        if body is not None
        else httpx.Response(status_code, request=request, text="Error message")
    )
    return error_class(response)


@pytest.mark.parametrize(
    "body,message,expected",
    [
        ({"detail": "Resource not found"}, "Other message", "Resource not found"),
        ({"detail": "Workspace 'default' not found"}, "Fallback", "Workspace 'default' not found"),
        ({"message": "Something went wrong"}, "Fallback", "Something went wrong"),
        ({"detail": "Specific", "message": "General"}, "Fallback", "Specific"),
        (None, "Error from message attribute", "Error from message attribute"),
        ({}, "Fallback message", "Fallback message"),
        ("Just a string", "Message attribute", "Message attribute"),
    ],
)
def test_format_api_error(body, message, expected):
    error = Mock(spec=["body", "message"])
    error.body = body
    error.message = message
    assert _format_api_error(error) == expected


def test_format_api_error_fallback_to_str():
    class APIErrorLike:
        body = None
        message = None

        def __str__(self) -> str:
            return "String representation of error"

    assert _format_api_error(APIErrorLike()) == "String representation of error"


def test_format_api_error_uses_typed_http_error_detail():
    error = _http_error(NotFoundError, 404, {"detail": "Workspace 'default' not found"})
    assert _format_api_error(error) == "Workspace 'default' not found"


def test_format_api_error_falls_back_to_response_text():
    error = _http_error(NemoHTTPError, 418)
    assert _format_api_error(error) == "Error message"


def test_format_api_error_ignores_non_string_message():
    class APIErrorLike:
        body = None
        message = 404

        def __str__(self) -> str:
            return "String representation of error"

    assert _format_api_error(APIErrorLike()) == "String representation of error"


@pytest.mark.parametrize(
    "error_class,status_code,expected_prefix,expected_hint",
    [
        (NotFoundError, 404, "Not found:", "Check the resource name/ID"),
        (BadRequestError, 400, "Bad request:", "Check your input"),
        (AuthenticationError, 401, "Authentication error:", "NHX_ACCESS_TOKEN"),
        (PermissionDeniedError, 403, "Permission denied:", "not have access"),
        (ConflictError, 409, "Conflict:", "already exist"),
        (RateLimitError, 429, "Rate limit exceeded:", "Wait a moment"),
        (InternalServerError, 500, "Server error:", "server-side issue"),
    ],
)
def test_handle_api_status_errors(capsys, error_class, status_code, expected_prefix, expected_hint):
    error = _http_error(error_class, status_code)

    with pytest.raises(typer.Exit) as exc_info:
        handle_exception(error)

    assert exc_info.value.exit_code == DOCUMENTED_REMOTE_ERROR_EXIT_CODE
    captured = capsys.readouterr()
    assert expected_prefix in captured.err
    assert f"({status_code})" in captured.err
    assert expected_hint in captured.err


def test_handle_api_connection_error(capsys):
    request = httpx.Request("GET", "http://test/apis/test/v2/things")
    error = NemoTransportError(httpx.ConnectError("Could not connect", request=request))

    with pytest.raises(typer.Exit) as exc_info:
        handle_exception(error)

    assert exc_info.value.exit_code == DOCUMENTED_REMOTE_ERROR_EXIT_CODE
    captured = capsys.readouterr()
    assert "Connection error:" in captured.err
    assert "base-url" in captured.err


def test_handle_plugin_transport_error_as_connection_error(capsys):
    request = httpx.Request("GET", "http://test/apis/auth/v2/access-keys")
    error = plugin_errors.NemoTransportError(httpx.ConnectError("Could not connect", request=request))

    with pytest.raises(typer.Exit) as exc_info:
        handle_exception(error)

    assert exc_info.value.exit_code == DOCUMENTED_REMOTE_ERROR_EXIT_CODE
    captured = capsys.readouterr()
    assert "Connection error:" in captured.err
    assert "Request: GET http://test/apis/auth/v2/access-keys" in captured.err
    assert "base-url" in captured.err


def test_handle_plugin_timeout_as_timeout_error(capsys):
    request = httpx.Request("GET", "http://test/apis/auth/v2/access-keys")
    error = plugin_errors.NemoTransportError(httpx.ReadTimeout("timed out", request=request))

    with pytest.raises(typer.Exit) as exc_info:
        handle_exception(error)

    assert exc_info.value.exit_code == DOCUMENTED_REMOTE_ERROR_EXIT_CODE
    captured = capsys.readouterr()
    assert "Timeout error:" in captured.err
    assert "Request: GET http://test/apis/auth/v2/access-keys" in captured.err
    assert "request timed out" in captured.err


def test_handle_plugin_response_validation_error(capsys):
    request = httpx.Request("GET", "http://test/apis/auth/v2/access-keys")
    response = httpx.Response(200, request=request, json={"unexpected": True})
    error = plugin_errors.NemoResponseValidationError(response, ValueError("invalid response"))

    with pytest.raises(typer.Exit) as exc_info:
        handle_exception(error)

    assert exc_info.value.exit_code == DOCUMENTED_REMOTE_ERROR_EXIT_CODE
    captured = capsys.readouterr()
    assert "API response error:" in captured.err
    assert "Request: GET http://test/apis/auth/v2/access-keys" in captured.err


def test_handle_plugin_response_validation_error_prints_failing_fields(capsys):
    class Status(BaseModel):
        model_config = ConfigDict(extra="forbid")

        message: str

    body = {"message": "running", "trials": 3}
    request = httpx.Request("GET", "http://test/apis/evals/v2/runs/r1")
    response = httpx.Response(200, request=request, json=body)
    with pytest.raises(ValidationError) as validation_error:
        Status.model_validate(body)
    error = plugin_errors.NemoResponseValidationError(response, validation_error.value)

    with pytest.raises(typer.Exit):
        handle_exception(error)

    err = " ".join(capsys.readouterr().err.split())  # Rich wraps long lines.
    assert "did not match Status" in err
    assert "trials: Extra inputs are not permitted (extra_forbidden)" in err
    assert "API response error: running" not in err


def test_handle_plugin_unprocessable_entity_error(capsys):
    request = httpx.Request("POST", "http://test/apis/auth/v2/access-keys")
    response = httpx.Response(422, request=request, json={"detail": "Invalid key description"})
    error = plugin_errors.UnprocessableEntityError(response)

    with pytest.raises(typer.Exit) as exc_info:
        handle_exception(error)

    assert exc_info.value.exit_code == DOCUMENTED_REMOTE_ERROR_EXIT_CODE
    captured = capsys.readouterr()
    assert "Invalid input: (422) Invalid key description" in captured.err
    assert "Check your input values" in captured.err


def test_handle_api_timeout_error(capsys):
    request = httpx.Request("GET", "http://test/apis/test/v2/things")
    error = NemoTransportError(httpx.ConnectTimeout("timed out", request=request))

    with pytest.raises(typer.Exit) as exc_info:
        handle_exception(error)

    assert exc_info.value.exit_code == DOCUMENTED_REMOTE_ERROR_EXIT_CODE
    captured = capsys.readouterr()
    assert "Timeout error:" in captured.err
    assert "timed out" in captured.err


def test_handle_api_status_error(capsys):
    error = _http_error(NemoHTTPError, 418, {"detail": "I'm a teapot"})

    with pytest.raises(typer.Exit) as exc_info:
        handle_exception(error)

    assert exc_info.value.exit_code == DOCUMENTED_REMOTE_ERROR_EXIT_CODE
    captured = capsys.readouterr()
    assert "API error:" in captured.err
    assert "(418)" in captured.err


def test_handle_api_status_error_prints_request_context(capsys):
    error = _http_error(
        NemoHTTPError,
        418,
        {"detail": "short and stout"},
        method="POST",
        url="http://test/apis/models/v2/workspaces/default/models",
    )

    with pytest.raises(typer.Exit) as exc_info:
        handle_exception(error)

    assert exc_info.value.exit_code == DOCUMENTED_REMOTE_ERROR_EXIT_CODE
    captured = capsys.readouterr()
    assert "API error:" in captured.err
    assert "Request: POST http://test/apis/models/v2/workspaces/default/models" in captured.err
    assert "Target: models API route /apis/models/v2/workspaces/default/models" in captured.err


def test_handle_generic_api_error(capsys):
    error = NemoClientError("Generic API error")

    with pytest.raises(typer.Exit) as exc_info:
        handle_exception(error)

    assert exc_info.value.exit_code == DOCUMENTED_REMOTE_ERROR_EXIT_CODE
    captured = capsys.readouterr()
    assert "API error:" in captured.err


def _make_mock_context(info_name: str, parent: click.Context | None = None) -> MagicMock:
    mock_ctx = MagicMock(spec=click.Context)
    mock_ctx.info_name = info_name
    mock_ctx.parent = parent
    mock_ctx.command = MagicMock()
    return mock_ctx


def test_handle_usage_error_with_context(capsys):
    mock_parent_ctx = _make_mock_context("nhx", parent=None)
    mock_ctx = _make_mock_context("model", parent=mock_parent_ctx)
    error = click.UsageError("Invalid option value", ctx=mock_ctx)

    with pytest.raises(SystemExit) as exc_info:
        handle_exception(error)

    assert exc_info.value.code == 2
    captured = capsys.readouterr()
    assert "Error:" in captured.err
    assert "Invalid option value" in captured.err
    assert "Usage:" in captured.err
    assert "model" in captured.err


def test_handle_usage_error_without_context(capsys):
    error = click.UsageError("Invalid option value")

    with pytest.raises(SystemExit) as exc_info:
        handle_exception(error)

    assert exc_info.value.code == 2
    captured = capsys.readouterr()
    assert "Error:" in captured.err
    assert "Invalid option value" in captured.err


def test_handle_missing_parameter(capsys):
    mock_parent_ctx = _make_mock_context("nhx", parent=None)
    mock_ctx = _make_mock_context("create", parent=mock_parent_ctx)

    mock_param = MagicMock(spec=click.Option)
    mock_param.opts = ["--name"]
    mock_param.name = "name"
    mock_param.type = click.STRING
    mock_param.type.get_missing_message = MagicMock(return_value=None)
    mock_param.help = "The resource name"  # Help text shown when param has it

    error = click.MissingParameter(param=mock_param, ctx=mock_ctx)

    with pytest.raises(SystemExit) as exc_info:
        handle_exception(error)

    assert exc_info.value.code == 2
    captured = capsys.readouterr()
    assert "Error:" in captured.err
    assert "<NAME>" in captured.err  # Parameter name shown
    assert "resource name" in captured.err  # Help text on same line


def test_handle_typer_exit(capsys):
    """typer.Exit should be re-raised with its original exit code (not treated as an error)."""
    error = typer.Exit(code=0)

    with pytest.raises(typer.Exit) as exc_info:
        handle_exception(error)

    # Exit code should be preserved, not converted to 1
    assert exc_info.value.exit_code == 0
    # No error message should be printed for Exit(0)
    captured = capsys.readouterr()
    assert "Error:" not in captured.err


def test_handle_unexpected_error(capsys):
    error = ValueError("Something unexpected happened")

    with pytest.raises(typer.Exit) as exc_info:
        handle_exception(error)

    assert exc_info.value.exit_code == 1
    captured = capsys.readouterr()
    assert "Unexpected error:" in captured.err
    assert "Something unexpected happened" in captured.err
    assert "verbose" in captured.err


def test_handle_missing_dependency(capsys):
    error = ModuleNotFoundError("No module named 'deepagents'", name="deepagents")

    with pytest.raises(typer.Exit) as exc_info:
        handle_exception(error)

    assert exc_info.value.exit_code == 1
    captured = capsys.readouterr()
    assert "Missing dependency:" in captured.err
    assert "deepagents" in captured.err
    assert "Unexpected error" not in captured.err


@pytest.mark.parametrize(
    "debug_enabled,should_show_traceback",
    [
        (True, True),
        (False, False),
    ],
)
def test_verbose_mode_traceback(capsys, debug_enabled, should_show_traceback):
    error = _http_error(NotFoundError, 404, {"detail": "Resource not found"})

    import logging

    logger = logging.getLogger("nemo_helix_ext.cli")
    original_level = logger.level
    try:
        logger.setLevel(logging.DEBUG if debug_enabled else logging.WARNING)
        with pytest.raises(typer.Exit):
            handle_exception(error)
    finally:
        logger.setLevel(original_level)

    captured = capsys.readouterr()
    if should_show_traceback:
        assert "DEBUG: Full traceback:" in captured.err
    else:
        assert "DEBUG: Full traceback:" not in captured.err


def test_decorator_catches_and_handles_errors(capsys):
    from nemo_helix_plugin.cli_error_handling import handle_errors

    @handle_errors
    def failing_function():
        raise _http_error(NotFoundError, 404)

    with pytest.raises(typer.Exit) as exc_info:
        failing_function()

    assert exc_info.value.exit_code == DOCUMENTED_REMOTE_ERROR_EXIT_CODE
    captured = capsys.readouterr()
    assert "Not found:" in captured.err


def test_decorator_lets_a_declined_confirmation_abort(capsys):
    from nemo_helix_plugin.cli_error_handling import handle_errors

    @handle_errors
    def declined():
        raise click.Abort()

    with pytest.raises(click.Abort):
        declined()

    assert "Unexpected error" not in capsys.readouterr().err


def test_not_found_prints_server_message(capsys):
    """NotFoundError prints the server's detail (e.g. workspace not found) on its own line."""
    error = _http_error(NotFoundError, 404, {"detail": "Workspace 'default' not found"})

    with pytest.raises(typer.Exit) as exc_info:
        handle_exception(error)

    assert exc_info.value.exit_code == DOCUMENTED_REMOTE_ERROR_EXIT_CODE
    captured = capsys.readouterr()
    assert "Not found:" in captured.err
    assert "Workspace 'default' not found" in captured.err


def test_not_found_prints_request_context_and_404_hint(capsys):
    error = _http_error(
        NotFoundError, 404, {"detail": "Not Found"}, url="http://test/apis/agents/v2/workspaces/default/agents"
    )

    with pytest.raises(typer.Exit) as exc_info:
        handle_exception(error)

    assert exc_info.value.exit_code == DOCUMENTED_REMOTE_ERROR_EXIT_CODE
    captured = capsys.readouterr()
    assert "Request: GET http://test/apis/agents/v2/workspaces/default/agents" in captured.err
    assert "Target: agents API route /apis/agents/v2/workspaces/default/agents" in captured.err
    assert "resource does not exist" in captured.err
    assert "endpoint is not deployed" in captured.err
    assert "nemo config view" in captured.err


def test_not_found_hint_fallback_when_no_ctx(capsys):
    """NotFoundError hint without context only says to check the resource name/ID (no list command)."""
    error = _http_error(NotFoundError, 404)

    with pytest.raises(typer.Exit) as exc_info:
        handle_exception(error)

    assert exc_info.value.exit_code == DOCUMENTED_REMOTE_ERROR_EXIT_CODE
    captured = capsys.readouterr()
    assert "Not found:" in captured.err
    assert "Check the resource name/ID" in captured.err
    assert "list" not in captured.err


def test_handle_invalid_search_pattern_error(capsys):
    """InvalidSearchPatternError (bare value) shows the --filter formats and examples."""
    error = InvalidSearchPatternError("nemo")

    with pytest.raises(typer.Exit) as exc_info:
        handle_exception(error)

    assert exc_info.value.exit_code == 2
    captured = capsys.readouterr()
    assert "Invalid filter value" in captured.err
    assert "nemo" in captured.err
    assert "Examples:" in captured.err
    assert "--filter" in captured.err
    assert "--filter.name" in captured.err
    assert "--help" in captured.err
    # Regression: the old message referenced a nonexistent option and stale format.
    assert "--search" not in captured.err
    assert "field=value" not in captured.err


def test_handle_invalid_search_pattern_error_with_json(capsys):
    """InvalidSearchPatternError (invalid JSON) shows parse error and input."""
    error = InvalidSearchPatternError(
        '{"name": ["nemo", "djs]}',
        parse_error="Unterminated string starting at: line 1 column 19 (char 18)",
    )

    with pytest.raises(typer.Exit) as exc_info:
        handle_exception(error)

    assert exc_info.value.exit_code == 2
    captured = capsys.readouterr()
    assert "Invalid filter JSON" in captured.err
    assert "Unterminated string" in captured.err
    assert "Your input:" in captured.err
    assert "djs]}" in captured.err
    assert "--filter" in captured.err
    assert "--help" in captured.err
    assert "--search" not in captured.err


def test_decorator_passes_through_success():
    from nemo_helix_plugin.cli_error_handling import handle_errors

    @handle_errors
    def successful_function():
        return "success"

    result = successful_function()
    assert result == "success"


def _make_mock_context_with_commands(info_name: str, commands: dict, parent: click.Context | None = None) -> MagicMock:
    ctx = _make_mock_context(info_name, parent)
    ctx.command.commands = commands
    return ctx


def test_not_found_hint_shows_specific_list_cmd(capsys):
    """NotFoundError hint shows the specific list command when the parent group has one."""
    root_ctx = _make_mock_context("nhx", parent=None)
    group_ctx = _make_mock_context_with_commands("models", {"list": MagicMock(), "get": MagicMock()}, parent=root_ctx)
    cmd_ctx = _make_mock_context("get", parent=group_ctx)

    error = _http_error(NotFoundError, 404)

    with pytest.raises(typer.Exit):
        handle_exception(error, ctx=cmd_ctx)

    captured = capsys.readouterr()
    assert "nemo models list" in captured.err
    assert "Check the resource name/ID" in captured.err


def test_not_found_hint_omits_list_when_no_list_subcommand(capsys):
    """NotFoundError hint does not suggest a list command when the parent group has none."""
    root_ctx = _make_mock_context("nhx", parent=None)
    group_ctx = _make_mock_context_with_commands("models", {"get": MagicMock()}, parent=root_ctx)
    cmd_ctx = _make_mock_context("get", parent=group_ctx)

    error = _http_error(NotFoundError, 404)

    with pytest.raises(typer.Exit):
        handle_exception(error, ctx=cmd_ctx)

    captured = capsys.readouterr()
    assert "Check the resource name/ID" in captured.err
    assert "list" not in captured.err


@pytest.mark.parametrize(
    "body_detail,has_list_cmd,expect_list_hint",
    [
        ("Resource not found", True, True),
        ("Upstream returned 404", True, True),
        ("Internal processing failed", True, False),
        ("Resource not found", False, False),
    ],
)
def test_internal_server_error_hint(capsys, body_detail, has_list_cmd, expect_list_hint):
    """InternalServerError shows list hint when body contains 'not found'/'404' and parent has a list command; otherwise shows generic hint."""
    root_ctx = _make_mock_context("nhx", parent=None)
    commands = {"list": MagicMock(), "get": MagicMock()} if has_list_cmd else {"get": MagicMock()}
    group_ctx = _make_mock_context_with_commands("models", commands, parent=root_ctx)
    cmd_ctx = _make_mock_context("get", parent=group_ctx)

    error = _http_error(InternalServerError, 500, {"detail": body_detail})

    with pytest.raises(typer.Exit):
        handle_exception(error, ctx=cmd_ctx)

    captured = capsys.readouterr()
    assert "Server error:" in captured.err
    if expect_list_hint:
        assert "nemo models list" in captured.err
        assert "server-side issue" not in captured.err
    else:
        assert "server-side issue" in captured.err
        assert "list" not in captured.err


@pytest.mark.parametrize(
    "message",
    [
        "Missing workspace argument",
        "Missing path parameter 'workspace' for GET /apis/secrets/v2/workspaces/{workspace}/secrets",
        "workspace must be provided when the client has no default workspace",
    ],
)
def test_missing_workspace_value_error_is_usage_error(capsys, message):
    """The typed client's unresolved-workspace ValueErrors map to the friendly exit-2 message."""
    with pytest.raises(typer.Exit) as exc_info:
        handle_exception(ValueError(message))

    assert exc_info.value.exit_code == 2
    captured = capsys.readouterr()
    assert "Missing workspace:" in captured.err
    assert "--workspace" in captured.err


def test_pydantic_validation_error_is_usage_error(capsys):
    """Client-side request-model validation failures are reported as invalid input with exit code 2."""
    from nemo_helix_plugin.secrets.types import HelixSecretCreateRequest
    from pydantic import ValidationError

    try:
        HelixSecretCreateRequest(name="x", value="v")
    except ValidationError as error:
        with pytest.raises(typer.Exit) as exc_info:
            handle_exception(error)
    else:  # pragma: no cover - guards the test's own assumption
        raise AssertionError("expected a validation error")

    assert exc_info.value.exit_code == 2
    captured = capsys.readouterr()
    assert "Invalid input:" in captured.err
    assert "name" in captured.err
    assert "--help" in captured.err


def test_pydantic_validation_error_keeps_pattern_brackets(capsys):
    """Validation messages are printed verbatim; Rich must not parse ``[a-z]`` in a regex as markup."""
    from nemo_helix_plugin.entity_naming import NAME_PATTERN
    from nemo_helix_plugin.secrets.types import HelixSecretCreateRequest
    from pydantic import ValidationError

    try:
        HelixSecretCreateRequest(name="name with spaces", value="v")
    except ValidationError as error:
        with pytest.raises(typer.Exit) as exc_info:
            handle_exception(error)
    else:  # pragma: no cover - guards the test's own assumption
        raise AssertionError("expected a validation error")

    assert exc_info.value.exit_code == 2
    captured = capsys.readouterr()
    assert NAME_PATTERN in captured.err


def test_api_error_detail_keeps_square_brackets(capsys):
    """Server error details are printed verbatim, including bracketed text such as a 422 ``loc`` list."""
    pattern = "^[a-z](?!.*--)[a-z0-9\\-@.+_]{1,62}(?<!-)$"
    detail = f"name: String should match pattern '{pattern}' (loc=['body', 'name'])"
    request = httpx.Request("POST", "http://test/apis/core/v2/workspaces")
    response = httpx.Response(422, request=request, json={"detail": detail})
    error = plugin_errors.UnprocessableEntityError(response)

    with pytest.raises(typer.Exit):
        handle_exception(error)

    captured = capsys.readouterr()
    assert pattern in captured.err
    assert "['body', 'name']" in captured.err


@pytest.mark.parametrize("text", ["[/bold] closing tag first", "unbalanced [/] tag", "[link=x]text"])
def test_error_text_that_looks_like_markup_is_printed_not_parsed(capsys, text):
    """Bracketed text in an error must neither be dropped nor raise rich.errors.MarkupError."""
    with pytest.raises(typer.Exit):
        handle_exception(_http_error(BadRequestError, 400, {"detail": text}))

    assert text in capsys.readouterr().err
