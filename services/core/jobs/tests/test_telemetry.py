# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from importlib.metadata import PackageNotFoundError
from unittest.mock import patch

import pytest
from nemo_helix_plugin.jobs.telemetry import build_job_telemetry_custom_fields, stamp_job_telemetry_plugins
from nemo_helix_plugin.telemetry.handler import QueuedEvent, _redact_endpoint, build_payload
from nhx.core.jobs.telemetry import (
    _pending_job_run_events,
    _send_job_run_event,
    _source_client_version,
    build_job_run_telemetry,
    emit_job_run_event,
)


@pytest.mark.parametrize(
    ("versions", "expected", "lookups"),
    [
        ({"nemo-helix": "0.10.0", "nhx-jobs": "0.0.0"}, "0.10.0", ["nemo-helix"]),
        ({"nhx-jobs": "0.10.1"}, "0.10.1", ["nemo-helix", "nhx-jobs"]),
        ({}, "undefined", ["nemo-helix", "nhx-jobs"]),
    ],
)
def test_source_client_version_uses_available_distribution(
    versions: dict[str, str], expected: str, lookups: list[str]
) -> None:
    def installed_version(distribution: str) -> str:
        if distribution not in versions:
            raise PackageNotFoundError(distribution)
        return versions[distribution]

    with patch("nhx.core.jobs.telemetry.installed_version", side_effect=installed_version) as version:
        assert _source_client_version() == expected
    assert [call.args[0] for call in version.call_args_list] == lookups


def test_build_job_run_telemetry_uses_stamped_session_id() -> None:
    event = build_job_run_telemetry(
        source="customer project",
        status="completed",
        status_details={"model": "private-model", "input_tokens": "12", "output_tokens": 7},
        custom_fields=build_job_telemetry_custom_fields(
            "session-123",
            plugins=["nemo-data-designer-plugin", "safe_synthesizer"],
        ),
        created_at=datetime(2026, 9, 10, 12, 0, tzinfo=timezone.utc),
        updated_at=datetime(2026, 9, 10, 12, 0, 5, tzinfo=timezone.utc),
    )

    assert event is not None
    assert event.session_id == "session-123"
    assert event.event.job_type == "custom"
    assert event.event.task_status == "completed"
    assert event.event.duration_sec == 5.0
    assert event.event.plugins == ["data-designer", "safe-synthesizer"]
    # A model reported by anything but a post-training job is never sent.
    assert event.event.model == "undefined"
    assert event.event.input_tokens == 12
    assert event.event.output_tokens == 7
    assert event.event.token_counts_source == "job-summary"
    # Two different recognized tools are not attributed arbitrarily to one.
    assert event.event.tool_category == "unknown"


def test_build_job_run_telemetry_returns_none_without_session_id() -> None:
    event = build_job_run_telemetry(
        source="job",
        status="completed",
        status_details={},
        custom_fields={},
        created_at=None,
        updated_at=None,
    )

    assert event is None


def test_build_payload_matches_job_run_wire_contract() -> None:
    event = build_job_run_telemetry(
        source="evaluation",
        status="cancelled",
        status_details={"input_tokens": None, "output_tokens": "bad"},
        custom_fields=build_job_telemetry_custom_fields("session-123", plugins=["anonymizer"]),
        created_at=None,
        updated_at=None,
    )
    assert event is not None

    timestamp = datetime(2026, 9, 10, 12, 0, 0, 123000, tzinfo=timezone.utc)
    payload = build_payload(
        [QueuedEvent(event=event.event, timestamp=timestamp)],
        source_client_version="nhx-jobs",
        session_id=event.session_id,
    )

    assert payload["eventSchemaVer"] == "1.12"
    assert payload["sessionId"] == "session-123"
    assert payload["events"][0]["name"] == "job_run"
    assert payload["events"][0]["ts"] == "2026-09-10T12:00:00.123Z"
    params = payload["events"][0]["parameters"]
    assert params["nemoSource"] == "platform"
    assert params["taskStatus"] == "canceled"
    assert params["jobType"] == "evaluation"
    assert params["plugins"] == ["anonymizer"]
    assert params["model"] == "undefined"
    assert params["inputTokens"] == -1
    assert params["outputTokens"] == -1
    assert params["tokenCountsSource"] == "unknown"
    assert params["toolCategory"] == "unknown"


@pytest.mark.parametrize(
    "raw,expected",
    [(None, -1), (0, 0), ("12", 12), (-2, -1), (True, -1), (float("inf"), -1), (2**63, -1), (-0.5, -1), (1.5, -1)],
)
def test_token_count_provenance_and_bounds(raw: object, expected: int) -> None:
    telemetry = build_job_run_telemetry(
        source="custom",
        status="completed",
        status_details={"input_tokens": raw},
        custom_fields=build_job_telemetry_custom_fields(
            "session-123", plugins=["nemo-agent-optimization-plugin-run-strategy"]
        ),
        created_at=None,
        updated_at=None,
    )
    assert telemetry is not None
    assert telemetry.event.input_tokens == expected
    assert telemetry.event.output_tokens == -1
    assert telemetry.event.token_counts_source == ("job-summary" if expected >= 0 else "unknown")
    assert telemetry.event.tool_category == "agent-optimization"
    assert telemetry.event.event_id.version == 4


@pytest.mark.parametrize(
    ("source", "plugins", "expected"),
    [
        (" Data Designer ", [], "data-designer"),
        (" DATA_DESIGNER ", [], "data-designer"),
        (" post training ", [], "post-training"),
        ("unknown source", ["nemo-evals-plugin"], "evals"),
        ("unknown source", [], "unknown"),
    ],
)
def test_job_tool_category_normalizes_source_and_preserves_plugin_lookup(
    source: str, plugins: list[str], expected: str
) -> None:
    telemetry = build_job_run_telemetry(
        source=source,
        status="completed",
        status_details={},
        custom_fields=build_job_telemetry_custom_fields("session-123", plugins=plugins),
        created_at=None,
        updated_at=None,
    )
    assert telemetry is not None
    assert telemetry.event.tool_category == expected


@pytest.mark.parametrize(
    ("service_name", "expected"),
    [
        ("nemo-agents-plugin", "agents"),
        ("nemo-agents-plugin-execute", "agents"),
        ("nemo-agents-plugin-package", "agents"),
        ("agent-hardener", "other"),
        ("nemo-agent-optimization-plugin-run-strategy", "agent-optimization"),
        ("nemo-anonymizer-plugin", "anonymizer"),
        ("nemo-anonymizer-plugin.evaluate", "anonymizer"),
        ("builder.build", "other"),
        ("customization", "post-training"),
        ("nemo-data-designer-plugin", "data-designer"),
        ("data-designer.retrieval-generate", "data-designer"),
        ("nemo-evals", "evals"),
        ("nemo-evals.agent-evaluate", "evals"),
        ("nemo-evals.retrieve-eval", "evals"),
        ("nemo-auditor", "garak"),
        ("safe-synthesizer", "safe-synthesizer"),
        ("user-sim.conversations", "other"),
    ],
)
def test_every_job_submitting_plugin_has_a_tool_category(service_name: str, expected: str) -> None:
    # The job route factory uses the service name as the job source and stamps it as the plugin.
    telemetry = build_job_run_telemetry(
        source=service_name,
        status="completed",
        status_details={},
        custom_fields=stamp_job_telemetry_plugins(build_job_telemetry_custom_fields("session-123"), service_name),
        created_at=None,
        updated_at=None,
    )
    assert telemetry is not None
    assert telemetry.event.tool_category == expected


@pytest.mark.parametrize(
    ("reported", "expected"),
    [
        ("meta-llama/Llama-3.1-8B-Instruct", "meta-llama/Llama-3.1-8B-Instruct"),
        ("Qwen/Qwen2.5-7B-Instruct", "Qwen/Qwen2.5-7B-Instruct"),
        ("acme/private-model", "other"),
        ("my-team-model", "other"),
        ("nvidia", "other"),
        ("local", "local"),
        ("/home/someone/models/llama", "local"),
        ("~/models/llama", "local"),
        ("./checkpoints/run-1", "local"),
        ("C:\\models\\llama", "local"),
        ("https://user:token@example.test/org/model", "other"),
        ("workspace/team/model", "other"),
        ("model name with spaces", "other"),
        (None, "undefined"),
        ("", "undefined"),
        ({"name": "x"}, "undefined"),
    ],
)
def test_post_training_job_sends_only_a_public_model_id(reported: object, expected: str) -> None:
    telemetry = build_job_run_telemetry(
        source="customization",
        status="completed",
        status_details={"model": reported},
        custom_fields=build_job_telemetry_custom_fields("session-123"),
        created_at=None,
        updated_at=None,
    )
    assert telemetry is not None
    assert telemetry.event.model == expected


def test_redact_endpoint_strips_query_and_credentials() -> None:
    endpoint = "https://marker" + "@example.test:8443/events?debug=value"
    assert _redact_endpoint(endpoint) == "https://example.test:8443/events?<redacted>"


@pytest.mark.asyncio
async def test_send_job_run_event_skips_non_https_endpoint(monkeypatch: pytest.MonkeyPatch) -> None:
    event = build_job_run_telemetry(
        source="job",
        status="completed",
        status_details={},
        custom_fields=build_job_telemetry_custom_fields("session-123"),
        created_at=None,
        updated_at=None,
    )
    assert event is not None
    monkeypatch.setenv("NEMO_TELEMETRY_ENDPOINT", "http://marker" + "@example.test/events?debug=value")

    with patch("nemo_helix_plugin.telemetry.handler.AsyncClient") as async_client:
        await _send_job_run_event(event)

    async_client.assert_not_called()


@pytest.mark.asyncio
async def test_send_job_run_event_logs_only_redacted_endpoint(monkeypatch: pytest.MonkeyPatch) -> None:
    event = build_job_run_telemetry(
        source="job",
        status="completed",
        status_details={},
        custom_fields=build_job_telemetry_custom_fields("session-123"),
        created_at=None,
        updated_at=None,
    )
    assert event is not None
    monkeypatch.setenv("NEMO_TELEMETRY_ENDPOINT", "https://marker" + "@example.test/events?debug=value")

    async def raise_on_post(*_args: object, **_kwargs: object) -> None:
        raise RuntimeError("send failed")

    with (
        patch("nemo_helix_plugin.telemetry.handler.AsyncClient") as async_client,
        patch("nemo_helix_plugin.telemetry.handler.logger.debug") as debug,
    ):
        async_client.return_value.__aenter__.return_value.post.side_effect = raise_on_post
        await _send_job_run_event(event)

    debug.assert_any_call(
        "Telemetry POST failed to %s; routing events to DLQ", "https://example.test/events?<redacted>"
    )


@pytest.mark.asyncio
async def test_emit_job_run_event_keeps_task_until_it_finishes() -> None:
    event = build_job_run_telemetry(
        source="job",
        status="completed",
        status_details={},
        custom_fields=build_job_telemetry_custom_fields("session-123"),
        created_at=None,
        updated_at=None,
    )
    release = asyncio.Event()

    async def wait_for_release(_telemetry: object) -> None:
        await release.wait()

    with patch("nhx.core.jobs.telemetry._send_job_run_event", wait_for_release):
        emit_job_run_event(event)
        (task,) = _pending_job_run_events
        release.set()
        await task

    assert task not in _pending_job_run_events
