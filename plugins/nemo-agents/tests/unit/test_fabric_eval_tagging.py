# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import logging
from typing import Any

import pytest
from nemo_agents_plugin.agent_config import AgentConfig
from nemo_agents_plugin.fabric import eval_tagging
from nemo_agents_plugin.fabric.eval_tagging import eval_atif_extra, with_atif_extra
from nemo_agents_plugin.fabric.translator import translate_agent_config
from nemo_agents_plugin.utils import intake_ingest_workspaces
from nemo_helix_plugin.agents.eval_headers import (
    EVAL_SESSION_HEADER,
    EVAL_TEST_CASE_HEADER,
    EVAL_WORKSPACE_HEADER,
    EVALUATION_HEADER,
    encode_eval_header,
)
from nemo_helix_plugin.intake.span_attributes import EVAL_SESSION_ATTRIBUTE

INTAKE = "http://platform/apis/intake/v2/workspaces/{}/ingest/atif"

HEADERS = {
    EVAL_SESSION_HEADER: "job-1:case-1#2",
    EVALUATION_HEADER: "nightly",
    EVAL_TEST_CASE_HEADER: "case-1",
    EVAL_WORKSPACE_HEADER: "team-a",
}

TAGS = {
    "evaluation_context": {"evaluation_name": "nightly", "test_case_name": "case-1"},
    EVAL_SESSION_ATTRIBUTE: "job-1:case-1#2",
}


@pytest.fixture(autouse=True)
def _reset_warning_cache() -> None:
    eval_tagging._warn_unmatched_workspace.cache_clear()


def test_a_row_exported_to_its_evaluations_workspace_is_tagged() -> None:
    assert eval_atif_extra(HEADERS, export_workspaces=["team-a", "team-a"]) == TAGS


@pytest.mark.parametrize(
    "export_workspaces",
    [[], ["team-b"], ["team-a", "team-b"]],
    ids=["no-intake", "other-workspace", "one-sink-elsewhere"],
)
def test_a_row_whose_trace_could_reach_another_workspace_is_not_tagged(
    export_workspaces: list[str], caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level(logging.WARNING):
        assert eval_atif_extra(HEADERS, export_workspaces=export_workspaces) is None
        assert eval_atif_extra(HEADERS, export_workspaces=export_workspaces) is None

    assert len(caplog.records) == 1
    assert "team-a" in caplog.records[0].getMessage()


@pytest.mark.parametrize("missing", list(HEADERS))
def test_a_request_without_every_eval_header_is_not_tagged(missing: str) -> None:
    headers = {**HEADERS, missing: " "}

    assert eval_atif_extra(headers, export_workspaces=["team-a"]) is None


def _translated(atif: dict[str, Any] | None) -> Any:
    telemetry: dict[str, Any] = {"enabled": atif is not None, "provider": "relay"}
    if atif is not None:
        telemetry["atif"] = atif
    return translate_agent_config(
        AgentConfig.model_validate(
            {
                "config_format": "nemo-agents-spec-v1",
                "name": "test-agent",
                "default_harness": "deepagents",
                "harnesses": {"deepagents": {"kind": "deepagents", "settings": {}}},
                "models": {"default": {"provider": "nvidia", "model": "nvidia/test-model"}},
                "telemetry": telemetry,
            }
        )
    )


def _atif_extra(config: Any) -> Any:
    atif = config.relay.observability.atif
    return atif["extra"] if isinstance(atif, dict) else atif.extra


def test_the_tags_join_the_agents_own_atif_extra_on_a_copy() -> None:
    config = _translated({"enabled": True, "extra": {"team": "triage", EVAL_SESSION_ATTRIBUTE: "static"}})

    tagged = with_atif_extra(config, TAGS)

    assert _atif_extra(tagged) == {"team": "triage", **TAGS}
    assert _atif_extra(config) == {"team": "triage", EVAL_SESSION_ATTRIBUTE: "static"}


def test_a_config_without_relay_atif_is_left_alone() -> None:
    config = _translated(None)

    assert with_atif_extra(config, TAGS) is config


def test_intake_ingest_workspaces_lists_each_intake_sink() -> None:
    config = {
        "telemetry": {
            "atif": {
                "storage": [
                    {"type": "http", "endpoint": INTAKE.format("team-a")},
                    {"type": "http", "endpoint": "https://collector.example/v1/atif"},
                    {"type": "s3", "endpoint": INTAKE.format("team-c")},
                    {"type": "http", "endpoint": INTAKE.format("team-b") + "?x=1"},
                ]
            }
        }
    }

    assert intake_ingest_workspaces(config) == ["team-a", "team-b"]


def test_intake_ingest_workspaces_is_empty_when_telemetry_is_off() -> None:
    config = {"telemetry": {"enabled": False, "atif": {"storage": [{"type": "http", "endpoint": INTAKE.format("a")}]}}}

    assert intake_ingest_workspaces(config) == []


def test_percent_encoded_values_are_decoded_whitespace_and_all() -> None:
    headers = {
        EVAL_SESSION_HEADER: encode_eval_header("job-1: café 2 "),
        EVALUATION_HEADER: encode_eval_header("eval-1"),
        EVAL_TEST_CASE_HEADER: encode_eval_header(" café 2 "),
        EVAL_WORKSPACE_HEADER: encode_eval_header("team-a"),
    }

    extra = eval_atif_extra(headers, export_workspaces=["team-a"])

    assert extra == {
        "evaluation_context": {"evaluation_name": "eval-1", "test_case_name": " café 2 "},
        EVAL_SESSION_ATTRIBUTE: "job-1: café 2 ",
    }
