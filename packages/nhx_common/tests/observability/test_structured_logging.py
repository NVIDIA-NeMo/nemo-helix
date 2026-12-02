# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Unit tests for the structured-logging processors."""

from __future__ import annotations

import json
import logging
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from io import StringIO
from threading import Event
from unittest.mock import Mock

import pytest
from nhx.common.observability import context, otel, structured_logging, tracing
from nhx.common.observability.otel import OTELSettings, settings
from nhx.common.observability.structured_logging import _sanitize_log_strings, initialize_logging
from nhx.common.observability.task_logging import HelixTaskLoggingProvider
from opentelemetry._logs import SeverityNumber
from opentelemetry.exporter.otlp.proto.common._log_encoder import encode_logs
from opentelemetry.sdk._logs import LoggerProvider, LoggingHandler
from opentelemetry.sdk._logs.export import InMemoryLogRecordExporter
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider


@pytest.fixture(autouse=True)
def logging_state(monkeypatch):
    root = logging.getLogger()
    saved_handlers, saved_level = list(root.handlers), root.level
    monkeypatch.setattr(settings, "otel_logs_exporter", "none")
    monkeypatch.setattr(settings, "otel_sdk_disabled", False)
    monkeypatch.setattr(settings, "otel_python_log_auto_instrumentation", True)
    monkeypatch.setattr(settings, "extra_log_config", "")
    monkeypatch.setattr(settings, "log_internal_requests", False)
    monkeypatch.setattr(settings, "log_level", "INFO")
    monkeypatch.setattr(settings, "log_format", "plain")
    monkeypatch.setattr(otel, "_obs_initialized", False)
    yield
    structured_logging.clear_loggers()
    root.handlers[:] = saved_handlers
    root.setLevel(saved_level)


def _capture_console(output: StringIO) -> None:
    handler = logging.getLogger().handlers[0]
    assert isinstance(handler, logging.StreamHandler)
    handler.setStream(output)


@pytest.fixture
def flush_logs(monkeypatch):
    providers = []
    create_provider = structured_logging._new_logger_provider

    def capture_provider(resource):
        provider = create_provider(resource)
        providers.append(provider)
        return provider

    monkeypatch.setattr(structured_logging, "_new_logger_provider", capture_provider)

    def flush():
        assert providers[-1].force_flush()

    return flush


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("admin\n[ERROR] forged log line", "admin [ERROR] forged log line"),
        ("with\r\ncrlf", "with  crlf"),
        ("tab\tis fine", "tab\tis fine"),
        ("plain string", "plain string"),
        ("nel\x85next", "nel next"),
        ("ls\u2028lsep", "ls lsep"),
        ("ps\u2029psep", "ps psep"),
    ],
)
def test_sanitize_log_strings_replaces_newline_variants(raw: str, expected: str) -> None:
    event = {"event": "test", "user": raw}
    result = _sanitize_log_strings(logging.getLogger(), "info", event)
    assert result["user"] == expected


def test_sanitize_log_strings_leaves_non_string_values_alone() -> None:
    event = {"event": "test", "count": 5, "ok": True, "items": [1, 2, 3]}
    result = _sanitize_log_strings(logging.getLogger(), "info", event)
    assert result == event


def test_sanitize_log_strings_skips_clean_strings() -> None:
    event = {"event": "test", "name": "default/workspace"}
    result = _sanitize_log_strings(logging.getLogger(), "info", event)
    assert result["name"] == "default/workspace"


def test_sanitize_log_strings_sanitizes_event_key() -> None:
    """The 'event' key carries the primary log message — must be sanitized too."""
    event = {"event": "user input was: bad\ninjected line"}
    result = _sanitize_log_strings(logging.getLogger(), "info", event)
    assert result["event"] == "user input was: bad injected line"


def test_sanitize_log_strings_sanitizes_exception_field() -> None:
    """structlog.format_exc_info writes a multi-line traceback into 'exception'.

    The sanitizer must run after format_exc_info so attacker-controlled
    exception messages can't forge log entries.
    """
    event = {"event": "boom", "exception": "Traceback (most recent call last):\n  ...\nValueError: pwn"}
    result = _sanitize_log_strings(logging.getLogger(), "info", event)
    assert "\n" not in result["exception"]


@pytest.mark.parametrize("log_format", ["plain", "json"])
@pytest.mark.parametrize("logs_endpoint", [None, "http://logs:4318/custom"])
@pytest.mark.parametrize(
    ("logs_protocol", "general_protocol", "transport"),
    [
        (None, "grpc", "grpc"),
        (None, "http/protobuf", "http"),
        ("grpc", "http/protobuf", "grpc"),
        ("http/protobuf", "grpc", "http"),
    ],
)
def test_otlp_logging_exports_trace_context_and_structured_fields(
    monkeypatch, log_format, logs_endpoint, logs_protocol, general_protocol, transport
):
    resource = Resource.create({"service.name": "logging-test"})
    provider = LoggerProvider(resource=resource)
    exporter = InMemoryLogRecordExporter()
    tracer_provider = TracerProvider()
    monkeypatch.setattr(structured_logging, "_new_logger_provider", Mock(return_value=provider))
    exporter_factory = Mock(return_value=exporter)
    other_exporter_factory = Mock()
    other_transport = "http" if transport == "grpc" else "grpc"
    exporter_factories = {transport: exporter_factory, other_transport: other_exporter_factory}
    monkeypatch.setattr(structured_logging, "_otlp_log_exporter_class", exporter_factories.__getitem__)
    monkeypatch.setattr(settings, "otel_sdk_disabled", False)
    monkeypatch.setattr(settings, "otel_logs_exporter", "otlp")
    monkeypatch.setattr(settings, "otel_exporter_otlp_logs_protocol", logs_protocol)
    monkeypatch.setattr(settings, "otel_exporter_otlp_protocol", general_protocol)
    monkeypatch.setattr(settings, "otel_exporter_otlp_logs_endpoint", logs_endpoint)
    general_endpoint = "http://collector:4318/base/"
    monkeypatch.setattr(settings, "otel_exporter_otlp_endpoint", general_endpoint)
    monkeypatch.setattr(settings, "log_format", log_format)
    monkeypatch.setattr(settings, "log_level", "INFO")
    monkeypatch.setattr(settings, "extra_log_config", "")
    monkeypatch.setattr(settings, "log_internal_requests", False)
    root = logging.getLogger()
    saved_handlers, saved_level = list(root.handlers), root.level
    output = StringIO()
    try:
        initialize_logging(resource)
        handler = root.handlers[0]
        assert isinstance(handler, logging.StreamHandler)
        handler.setStream(output)
        with tracer_provider.get_tracer(__name__).start_as_current_span("test") as span:
            root.info("correlated log", extra={"job": "test-job"})
            root.info("sensitive log", extra={"sensitive": True})
            root.info("internal log", extra={"internal": True})
        provider.force_flush()
        logs = exporter.get_finished_logs()
        assert len(logs) == 1
        record = logs[0].log_record
        assert record.body == "correlated log"
        assert record.severity_number == SeverityNumber.INFO
        assert record.trace_id == span.get_span_context().trace_id
        assert record.span_id == span.get_span_context().span_id
        assert record.attributes is not None
        assert record.attributes["trace_id"] == f"{record.trace_id:032x}"
        assert record.attributes["span_id"] == f"{record.span_id:016x}"
        assert record.attributes["job"] == "test-job"
        assert logs[0].resource.attributes["service.name"] == "logging-test"
        assert "correlated log" in output.getvalue()
        assert "sensitive log" not in output.getvalue()
        assert "internal log" not in output.getvalue()
        if log_format == "json":
            assert json.loads(output.getvalue())["trace_id"] == f"{record.trace_id:032x}"
        expected_endpoint = logs_endpoint or (
            general_endpoint.rstrip("/") + "/v1/logs" if transport == "http" else general_endpoint
        )
        exporter_factory.assert_called_once_with(endpoint=expected_endpoint)
        other_exporter_factory.assert_not_called()
    finally:
        root.handlers[:] = saved_handlers
        root.setLevel(saved_level)
        provider.shutdown()
        tracer_provider.shutdown()


def test_log_protocol_settings_load_environment_and_default_to_grpc(monkeypatch):
    monkeypatch.delenv("OTEL_EXPORTER_OTLP_PROTOCOL", raising=False)
    monkeypatch.delenv("OTEL_EXPORTER_OTLP_LOGS_PROTOCOL", raising=False)
    defaults = OTELSettings()
    assert defaults.otel_exporter_otlp_protocol == "grpc"
    assert defaults.otel_exporter_otlp_logs_protocol is None

    monkeypatch.setenv("OTEL_EXPORTER_OTLP_PROTOCOL", "http/protobuf")
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_LOGS_PROTOCOL", "grpc")
    configured = OTELSettings()
    assert configured.otel_exporter_otlp_protocol == "http/protobuf"
    assert configured.otel_exporter_otlp_logs_protocol == "grpc"


@pytest.mark.parametrize(("exporter", "sdk_disabled"), [("none", False), ("otlp", True)])
def test_otlp_logging_respects_disabled_settings(monkeypatch, exporter, sdk_disabled):
    exporter_factory = Mock()
    monkeypatch.setattr(structured_logging, "_otlp_log_exporter_class", lambda transport: exporter_factory)
    monkeypatch.setattr(settings, "otel_logs_exporter", exporter)
    monkeypatch.setattr(settings, "otel_sdk_disabled", sdk_disabled)
    root = logging.getLogger()
    saved_handlers, saved_level = list(root.handlers), root.level
    try:
        initialize_logging()
        exporter_factory.assert_not_called()
        assert len([h for h in root.handlers if isinstance(h, LoggingHandler)]) == int(not sdk_disabled)
    finally:
        root.handlers[:] = saved_handlers
        root.setLevel(saved_level)


def test_initialize_logging_wires_sanitizer_into_chain() -> None:
    """Regression guard: 177 dismissed py/log-injection alerts depend on the sanitizer being in the chain."""
    import logging as stdlib_logging

    import structlog
    from nhx.common.observability.structured_logging import _sanitize_log_strings, initialize_logging

    root = stdlib_logging.getLogger()
    saved_handlers = list(root.handlers)
    saved_level = root.level
    try:
        root.handlers.clear()
        initialize_logging()
        # Locate the ProcessorFormatter by type, not handler index, so a future
        # refactor that reorders or adds handlers doesn't silently false-pass.
        formatters = [
            h.formatter for h in root.handlers if isinstance(h.formatter, structlog.stdlib.ProcessorFormatter)
        ]
        assert formatters, "initialize_logging() did not attach a structlog ProcessorFormatter"
        chain = getattr(formatters[0], "foreign_pre_chain", None) or []
        assert _sanitize_log_strings in chain, (
            "_sanitize_log_strings missing from structlog chain — log-injection defense is disabled"
        )
    finally:
        root.handlers.clear()
        root.handlers.extend(saved_handlers)
        root.setLevel(saved_level)


@pytest.mark.parametrize(("value", "expected"), [(None, True), ("true", True), ("false", False)])
def test_auto_instrumentation_environment(monkeypatch, value, expected):
    if value is None:
        monkeypatch.delenv("OTEL_PYTHON_LOG_AUTO_INSTRUMENTATION", raising=False)
    else:
        monkeypatch.setenv("OTEL_PYTHON_LOG_AUTO_INSTRUMENTATION", value)
    assert OTELSettings().otel_python_log_auto_instrumentation is expected


@pytest.mark.parametrize("enabled", [True, False])
@pytest.mark.parametrize("exporter_name", ["none", "otlp"])
@pytest.mark.parametrize("log_format", ["plain", "json"])
def test_handler_flag_exporter_and_console(monkeypatch, flush_logs, enabled, exporter_name, log_format):
    exporter_factory = Mock(return_value=InMemoryLogRecordExporter())
    monkeypatch.setattr(structured_logging, "_otlp_log_exporter_class", lambda transport: exporter_factory)
    monkeypatch.setattr(settings, "otel_python_log_auto_instrumentation", enabled)
    monkeypatch.setattr(settings, "otel_logs_exporter", exporter_name)
    monkeypatch.setattr(settings, "log_format", log_format)
    initialize_logging()
    root = logging.getLogger()
    assert len([h for h in root.handlers if isinstance(h, LoggingHandler)]) == int(enabled)
    output = StringIO()
    _capture_console(output)
    root.warning("console is alive")
    root.warning("secret", extra={"sensitive": True})
    assert "console is alive" in output.getvalue()
    assert "secret" not in output.getvalue()
    assert exporter_factory.call_count == int(enabled and exporter_name == "otlp")
    if enabled:
        flush_logs()
    if enabled and exporter_name == "otlp":
        assert len(exporter_factory.return_value.get_finished_logs()) == 1


@pytest.mark.parametrize("exporter_name", ["none", "otlp"])
def test_malformed_messages_do_not_interrupt_logging(monkeypatch, flush_logs, exporter_name):
    exporter = InMemoryLogRecordExporter()
    monkeypatch.setattr(structured_logging, "_otlp_log_exporter_class", lambda transport: lambda **kwargs: exporter)
    monkeypatch.setattr(settings, "otel_logs_exporter", exporter_name)
    initialize_logging()
    output = StringIO()
    _capture_console(output)

    logger = logging.getLogger(__name__)
    logger.warning("invalid count: %d", "not a number")
    logger.warning("valid %s", "message")
    flush_logs()

    assert output.getvalue().count("valid message") == 1
    assert "invalid count" not in output.getvalue()
    expected = ["valid message"] if exporter_name == "otlp" else []
    assert [record.log_record.body for record in exporter.get_finished_logs()] == expected


@pytest.mark.parametrize("internal_enabled", [True, False])
@pytest.mark.parametrize("level", [logging.DEBUG, logging.INFO, logging.WARNING, logging.ERROR, logging.CRITICAL])
def test_standard_handler_preserves_exceptions_context_and_filtering(monkeypatch, flush_logs, internal_enabled, level):
    exporter = InMemoryLogRecordExporter()
    monkeypatch.setattr(structured_logging, "_otlp_log_exporter_class", lambda transport: lambda **kwargs: exporter)
    monkeypatch.setattr(settings, "otel_logs_exporter", "otlp")
    monkeypatch.setattr(settings, "log_internal_requests", internal_enabled)
    monkeypatch.setattr(settings, "log_level", "DEBUG")
    initialize_logging(Resource.create({"service.name": "test-service"}))
    output = StringIO()
    root = logging.getLogger()
    _capture_console(output)

    @dataclass
    class JobContext(context.BaseContext):
        otel_prefix: str = "job"
        id: str = "job-123"

    app_ctx = context.AppContext(service_name="models", workspace="test-workspace").with_custom_ctx(JobContext())
    token = context._app_context.set(app_ctx)
    try:
        try:
            raise ValueError("failure details")
        except ValueError:
            root.log(level, "failed %s", "operation", exc_info=True, extra={"client": "test-client"})
            root.exception("secret", extra={"sensitive": True})
        root.info("internal", extra={"internal": True})
        root.info("user input: %s", "bad\nforged", extra={"user": "bad\nforged"})
    finally:
        context._app_context.reset(token)
    flush_logs()
    logs = exporter.get_finished_logs()
    assert len(logs) == 2 + int(internal_enabled)
    record = logs[0].log_record
    assert record.body == "failed operation"
    assert (
        record.severity_number
        == {
            logging.DEBUG: SeverityNumber.DEBUG,
            logging.INFO: SeverityNumber.INFO,
            logging.WARNING: SeverityNumber.WARN,
            logging.ERROR: SeverityNumber.ERROR,
            logging.CRITICAL: SeverityNumber.FATAL,
        }[level]
    )
    assert record.attributes is not None
    assert record.attributes["exception.type"] == "ValueError"
    assert record.attributes["exception.message"] == "failure details"
    stacktrace = record.attributes["exception.stacktrace"]
    assert isinstance(stacktrace, str)
    assert "ValueError: failure details" in stacktrace
    assert record.attributes["service"] == "models"
    assert record.attributes["workspace"] == "test-workspace"
    assert record.attributes["job.id"] == "job-123"
    assert record.attributes["client"] == "test-client"
    assert logs[-1].log_record.body == "user input: bad forged"
    assert logs[-1].log_record.attributes is not None
    assert logs[-1].log_record.attributes["user"] == "bad forged"
    assert "secret" not in output.getvalue()
    assert ("internal" in output.getvalue()) is internal_enabled


@pytest.mark.parametrize("disable_with", ["flag", "exporter"])
def test_reinitialization_emits_each_message_once(monkeypatch, flush_logs, disable_with):
    exporters = [InMemoryLogRecordExporter(), InMemoryLogRecordExporter()]
    factory = Mock(side_effect=exporters)
    monkeypatch.setattr(structured_logging, "_otlp_log_exporter_class", lambda transport: factory)
    monkeypatch.setattr(settings, "otel_logs_exporter", "otlp")
    initialize_logging()
    initialize_logging()
    root = logging.getLogger()
    output = StringIO()
    _capture_console(output)
    root.info("once")
    flush_logs()
    assert len(exporters[1].get_finished_logs()) == 1
    assert output.getvalue().count("once") == 1
    if disable_with == "flag":
        monkeypatch.setattr(settings, "otel_python_log_auto_instrumentation", False)
    else:
        monkeypatch.setattr(settings, "otel_logs_exporter", "none")
    initialize_logging()
    _capture_console(output)
    root.info("console after disabling export")
    assert output.getvalue().count("console after disabling export") == 1
    assert factory.call_count == 2


@pytest.mark.parametrize("internal_enabled", [False, True])
@pytest.mark.parametrize("shutdown_fails", [False, True])
@pytest.mark.parametrize("shutdown_path", ["reinitialize", "clear", "nested_clear", "extra_log_config"])
def test_exporter_shutdown_drains_logs_and_filters_stderr(
    monkeypatch, capsys, internal_enabled, shutdown_fails, shutdown_path
):
    logger = logging.getLogger(__name__)

    class RetiringExporter(InMemoryLogRecordExporter):
        def shutdown(self) -> None:
            if shutdown_path == "nested_clear":
                structured_logging.clear_loggers()
            logger.warning("exporter shutting down")
            logger.warning("sensitive shutdown message", extra={"sensitive": True})
            logger.warning("internal shutdown message", extra={"internal": True})
            super().shutdown()
            if shutdown_fails:
                raise RuntimeError("exporter shutdown failed")

    exporter = RetiringExporter()
    monkeypatch.setattr(structured_logging, "_otlp_log_exporter_class", lambda transport: lambda **kwargs: exporter)
    monkeypatch.setattr(settings, "otel_logs_exporter", "otlp")
    monkeypatch.setattr(settings, "log_internal_requests", internal_enabled)
    initialize_logging()
    logger.info("log before shutdown")

    if shutdown_path in {"clear", "nested_clear"}:
        structured_logging.clear_loggers()
    elif shutdown_path == "extra_log_config":
        monkeypatch.setattr(
            settings,
            "extra_log_config",
            '{"incremental": false, "disable_existing_loggers": false, "root": {"handlers": []}}',
        )
        structured_logging.apply_extra_log_config()
    else:
        monkeypatch.setattr(settings, "otel_python_log_auto_instrumentation", False)
        initialize_logging()
        logger.info("console after reinitialization")

    output = capsys.readouterr().err
    assert output.count("exporter shutting down") == 1
    if shutdown_path == "reinitialize":
        assert output.count("console after reinitialization") == 1
    else:
        assert not logging.getLogger().hasHandlers()
    assert "sensitive shutdown message" not in output
    assert output.count("internal shutdown message") == int(internal_enabled)
    assert output.count("Could not shut down the previous OpenTelemetry log provider") == int(shutdown_fails)
    assert ("RuntimeError: exporter shutdown failed" in output) is shutdown_fails
    assert [record.log_record.body for record in exporter.get_finished_logs()] == ["log before shutdown"]


@pytest.mark.parametrize("reinitialize", [False, True])
def test_overlapping_clear_loggers_keeps_shutdown_warnings_filtered(monkeypatch, capsys, reinitialize):
    logger = logging.getLogger(__name__)
    shutdown_started = Event()
    release_shutdown = Event()

    class BlockingExporter(InMemoryLogRecordExporter):
        def shutdown(self) -> None:
            shutdown_started.set()
            assert release_shutdown.wait(timeout=10)
            logger.warning("ordinary shutdown warning")
            logger.warning("sensitive shutdown warning", extra={"sensitive": True})
            super().shutdown()

    exporter = BlockingExporter()
    monkeypatch.setattr(structured_logging, "_otlp_log_exporter_class", lambda transport: lambda **kwargs: exporter)
    monkeypatch.setattr(settings, "otel_logs_exporter", "otlp")
    initialize_logging()

    shutdown = structured_logging.clear_loggers
    if reinitialize:
        monkeypatch.setattr(settings, "otel_python_log_auto_instrumentation", False)
        shutdown = initialize_logging

    with ThreadPoolExecutor(max_workers=2) as executor:
        first = executor.submit(shutdown)
        try:
            assert shutdown_started.wait(timeout=5)
            executor.submit(structured_logging.clear_loggers).result(timeout=5)
        finally:
            release_shutdown.set()
        first.result(timeout=5)

    output = capsys.readouterr().err
    assert output.count("ordinary shutdown warning") == 1
    assert "sensitive shutdown warning" not in output
    assert not logging.getLogger().hasHandlers()


@pytest.mark.parametrize("replace_root", [False, True])
def test_extra_log_config_only_shuts_down_detached_exporters(monkeypatch, replace_root):
    shutdown = Mock()

    class TrackingExporter(InMemoryLogRecordExporter):
        def shutdown(self) -> None:
            super().shutdown()
            shutdown()

    exporter = TrackingExporter()
    monkeypatch.setattr(structured_logging, "_otlp_log_exporter_class", lambda transport: lambda **kwargs: exporter)
    monkeypatch.setattr(settings, "otel_logs_exporter", "otlp")
    initialize_logging()
    logger = logging.getLogger(__name__)
    logger.info("log before extra config")

    config = {"root": {"handlers": []}} if replace_root else {"loggers": {"extra-config-test": {"level": "WARNING"}}}
    monkeypatch.setattr(
        settings, "extra_log_config", json.dumps({**config, "incremental": False, "disable_existing_loggers": False})
    )
    structured_logging.apply_extra_log_config()

    expected = ["log before extra config"]
    if replace_root:
        shutdown.assert_called_once()
    else:
        shutdown.assert_not_called()
        logger.info("log after extra config")
        expected.append("log after extra config")
    structured_logging.clear_loggers()
    shutdown.assert_called_once()
    assert [record.log_record.body for record in exporter.get_finished_logs()] == expected


@pytest.mark.parametrize("entrypoint", ["observability", "task"])
@pytest.mark.parametrize("enabled", [True, False])
def test_shared_observability_and_task_initialization(monkeypatch, flush_logs, entrypoint, enabled):
    """Repeated initialization keeps one working console and direct export path."""
    exporters = []

    def exporter_factory(**kwargs):
        exporter = InMemoryLogRecordExporter()
        exporters.append(exporter)
        return exporter

    monkeypatch.setattr(structured_logging, "_otlp_log_exporter_class", lambda transport: exporter_factory)
    monkeypatch.setattr(settings, "otel_logs_exporter", "otlp")
    monkeypatch.setattr(settings, "otel_python_log_auto_instrumentation", enabled)
    # Trace/metric initialization is independent of logging; avoid setting global providers.
    monkeypatch.setattr(tracing, "initialize_tracing", Mock())
    monkeypatch.setattr(tracing, "initialize_metrics", Mock())
    output = StringIO()

    def emit():
        logging.getLogger().info("%s initialized", entrypoint)

    if entrypoint == "task":
        provider = HelixTaskLoggingProvider()
        provider.configure_logging(level="INFO", log_format="json")
        provider.configure_logging(level="INFO", log_format="json")
        _capture_console(output)
        emit()
    else:
        otel.initialize_obs()
        otel.initialize_obs()
        _capture_console(output)
        emit()

    assert output.getvalue().count(f"{entrypoint} initialized") == 1
    assert len(logging.getLogger().handlers) == 1 + int(enabled)
    if enabled:
        flush_logs()
        assert len(exporters[-1].get_finished_logs()) == 1
    else:
        assert exporters == []


def test_direct_log_without_active_span(monkeypatch, flush_logs):
    exporter = InMemoryLogRecordExporter()
    monkeypatch.setattr(structured_logging, "_otlp_log_exporter_class", lambda transport: lambda **kwargs: exporter)
    monkeypatch.setattr(settings, "otel_logs_exporter", "otlp")
    initialize_logging()
    logging.getLogger().info("outside a span")
    flush_logs()
    records = exporter.get_finished_logs()
    assert len(records) == 1
    record = records[0].log_record
    assert record.body == "outside a span"
    assert record.trace_id == 0
    assert record.span_id == 0
    assert record.attributes is not None
    assert "trace_id" not in record.attributes
    assert "span_id" not in record.attributes


@pytest.mark.parametrize(
    ("source_path", "filename"),
    [
        ("/opt/application/src/worker.py", "worker.py"),
        (r"C:\application\src\worker.py", "worker.py"),
        ("worker.py", "worker.py"),
        ('/opt/application/src/quoted"worker.py', 'quoted"worker.py'),
    ],
)
def test_exported_source_metadata_keeps_filename_without_directories(monkeypatch, flush_logs, source_path, filename):
    exporter = InMemoryLogRecordExporter()
    monkeypatch.setattr(structured_logging, "_otlp_log_exporter_class", lambda transport: lambda **kwargs: exporter)
    monkeypatch.setattr(settings, "otel_logs_exporter", "otlp")
    initialize_logging()
    output = StringIO()
    _capture_console(output)
    record = logging.LogRecord("source-test", logging.INFO, source_path, 37, "message %s", ("preserved",), None, "run")
    logging.getLogger().handle(record)
    flush_logs()

    logs = exporter.get_finished_logs()
    assert len(logs) == 1
    exported = logs[0].log_record
    assert exported.body == "message preserved"
    assert exported.attributes is not None
    assert exported.attributes["code.file.path"] == filename
    assert exported.attributes["code.function.name"] == "run"
    assert exported.attributes["code.line.number"] == 37
    assert "message preserved" in output.getvalue()
    # The privacy policy affects outgoing OTel metadata, not other handlers.
    assert record.pathname == source_path


def test_encoded_otlp_source_paths_are_sanitized_before_truncation(monkeypatch, flush_logs):
    monkeypatch.setenv("OTEL_ATTRIBUTE_VALUE_LENGTH_LIMIT", "10")
    exporter = InMemoryLogRecordExporter()
    monkeypatch.setattr(structured_logging, "_otlp_log_exporter_class", lambda transport: lambda **kwargs: exporter)
    monkeypatch.setattr(settings, "otel_logs_exporter", "otlp")
    initialize_logging()
    root = logging.getLogger()
    sibling_output = StringIO()
    sibling = logging.StreamHandler(sibling_output)
    sibling.setFormatter(logging.Formatter("%(pathname)s %(code.filepath)s %(sample_value)s"))
    root.addHandler(sibling)

    source_path = "/internal-build/working/source/worker.py"
    legacy_source_path = r"C:\private-build\source\legacy.py"
    record = root.makeRecord(
        "source-test",
        logging.INFO,
        source_path,
        37,
        "bounded path",
        (),
        None,
        extra={"code.filepath": legacy_source_path, "sample_value": "line\nbreak"},
    )
    root.handle(record)
    flush_logs()

    request = encode_logs(exporter.get_finished_logs())
    record = request.resource_logs[0].scope_logs[0].log_records[0]
    attributes = {attribute.key: attribute.value.string_value for attribute in record.attributes}
    assert attributes["code.file.path"] == "worker.py"
    assert attributes["code.filepath"] == "legacy.py"
    assert attributes["sample_value"] == "line break"
    assert sibling_output.getvalue() == f"{source_path} {legacy_source_path} line\nbreak\n"


@pytest.mark.parametrize(
    ("source_path", "filename"),
    [
        ("/opt/application/src/worker.py", "worker.py"),
        (r"C:\application\src\worker.py", "worker.py"),
        ('/opt/application/src/quoted"worker.py', 'quoted"worker.py'),
    ],
)
def test_exported_exceptions_keep_details_without_source_directories(monkeypatch, flush_logs, source_path, filename):
    exporter = InMemoryLogRecordExporter()
    monkeypatch.setattr(structured_logging, "_otlp_log_exporter_class", lambda transport: lambda **kwargs: exporter)
    monkeypatch.setattr(settings, "otel_logs_exporter", "otlp")
    initialize_logging()
    source = "def fail():\n    raise ValueError('failure details')\nfail()\n"
    try:
        exec(compile(source, source_path, "exec"), {})
    except ValueError:
        logging.getLogger().exception("operation failed")
    flush_logs()

    logs = exporter.get_finished_logs()
    assert len(logs) == 1
    exported = logs[0].log_record
    assert exported.body == "operation failed"
    assert exported.severity_number == SeverityNumber.ERROR
    assert exported.attributes is not None
    assert exported.attributes["exception.type"] == "ValueError"
    assert exported.attributes["exception.message"] == "failure details"
    stacktrace = exported.attributes["exception.stacktrace"]
    assert isinstance(stacktrace, str)
    assert f'File "{filename}", line 2, in fail' in stacktrace
    assert "ValueError: failure details" in stacktrace
    assert source_path not in stacktrace
    assert __file__ not in stacktrace


def test_exported_chained_exception_group_keeps_frame_details(monkeypatch, flush_logs):
    exporter = InMemoryLogRecordExporter()
    monkeypatch.setattr(structured_logging, "_otlp_log_exporter_class", lambda transport: lambda **kwargs: exporter)
    monkeypatch.setattr(settings, "otel_logs_exporter", "otlp")
    initialize_logging()

    source_path = '/opt/application/src/worker", line 7, in nested.py'
    source = (
        "try:\n"
        "    raise ValueError('original failure')\n"
        "except ValueError as cause:\n"
        "    raise ExceptionGroup('group failure', [RuntimeError('member failure')]) from cause\n"
    )
    try:
        exec(compile(source, source_path, "exec"), {})
    except ExceptionGroup:
        logging.getLogger().exception("operation failed")
    flush_logs()

    attributes = exporter.get_finished_logs()[0].log_record.attributes
    assert attributes is not None
    stacktrace = attributes["exception.stacktrace"]
    assert isinstance(stacktrace, str)
    assert 'File "worker", line 7, in nested.py", line 2, in <module>' in stacktrace
    assert '|   File "worker", line 7, in nested.py", line 4, in <module>' in stacktrace
    assert "The above exception was the direct cause" in stacktrace
    assert "RuntimeError: member failure" in stacktrace
    assert source_path not in stacktrace


@pytest.mark.parametrize(
    "source_path",
    [
        "/opt/application/long-internal-build-directory/source/worker.py",
        '/a", line 7, in /secret-dir/worker.py',
    ],
)
def test_encoded_otlp_stacktrace_drops_truncated_frame_path(monkeypatch, flush_logs, source_path):
    monkeypatch.setenv("OTEL_ATTRIBUTE_VALUE_LENGTH_LIMIT", "64")
    exporter = InMemoryLogRecordExporter()
    monkeypatch.setattr(structured_logging, "_otlp_log_exporter_class", lambda transport: lambda **kwargs: exporter)
    monkeypatch.setattr(settings, "otel_logs_exporter", "otlp")
    initialize_logging()

    try:
        exec(compile("raise ValueError('failure details')", source_path, "exec"), {})
    except ValueError as exc:
        tb = exc.__traceback__
        assert tb is not None and tb.tb_next is not None
        # Keep the synthetic frame first so the limit cuts inside its path.
        logging.getLogger().error("operation failed", exc_info=(type(exc), exc, tb.tb_next))
    flush_logs()

    logs = exporter.get_finished_logs()
    assert len(logs) == 1
    record = encode_logs(logs).resource_logs[0].scope_logs[0].log_records[0]
    attributes = {attribute.key: attribute.value.string_value for attribute in record.attributes}
    assert attributes["exception.stacktrace"].splitlines() == ["Traceback (most recent call last):"]
    assert attributes["exception.type"] == "ValueError"
    assert attributes["exception.message"] == "failure details"


def test_only_marked_sensitive_records_are_dropped(monkeypatch, flush_logs):
    exporter = InMemoryLogRecordExporter()
    monkeypatch.setattr(structured_logging, "_otlp_log_exporter_class", lambda transport: lambda **kwargs: exporter)
    monkeypatch.setattr(settings, "otel_logs_exporter", "otlp")
    initialize_logging()
    output = StringIO()
    _capture_console(output)
    root = logging.getLogger()
    root.info("private content", extra={"sensitive": True})
    root.info("public content", extra={"sensitive": False, "sample_value": "example-value"})
    message = 'File "user/input.txt", line 7'
    try:
        raise ValueError(message)
    except ValueError:
        root.exception("private exception", extra={"sensitive": True})
        root.exception("public exception")
    flush_logs()

    logs = exporter.get_finished_logs()
    assert [item.log_record.body for item in logs] == ["public content", "public exception"]
    attributes = logs[0].log_record.attributes
    assert attributes is not None
    assert attributes["sample_value"] == "example-value"
    attributes = logs[1].log_record.attributes
    assert attributes is not None
    assert attributes["exception.message"] == message
    stacktrace = attributes["exception.stacktrace"]
    assert isinstance(stacktrace, str)
    assert message in stacktrace
    console = output.getvalue()
    assert "private content" not in console
    assert "private exception" not in console
    assert "public content" in console
    assert "public exception" in console
    assert message in console


def test_source_privacy_preserves_otlp_encoding_and_dropped_attribute_counts(monkeypatch, flush_logs):
    exporter = InMemoryLogRecordExporter()
    monkeypatch.setattr(structured_logging, "_otlp_log_exporter_class", lambda transport: lambda **kwargs: exporter)
    monkeypatch.setattr(settings, "otel_logs_exporter", "otlp")
    initialize_logging()
    logging.getLogger().info("bounded record", extra={f"field_{index}": index for index in range(200)})
    flush_logs()

    logs = exporter.get_finished_logs()
    assert len(logs) == 1
    request = encode_logs(logs)
    # Exercise the actual OTLP wire encoding without opening a connection.
    assert request.SerializeToString()
    record = request.resource_logs[0].scope_logs[0].log_records[0]
    assert record.body.string_value == "bounded record"
    assert record.dropped_attributes_count > 0
    attributes = {attribute.key: attribute.value for attribute in record.attributes}
    assert attributes["code.file.path"].string_value == "test_structured_logging.py"
