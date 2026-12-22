# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Unit tests for reading and classifying the pairs a Gym release declares."""

from __future__ import annotations

from pathlib import Path

import pytest

from e2e.gym_matrix.pairs import discover_pairs, load_overrides, pairs_for_run, pinned_pairs, select_pairs

NO_OVERRIDES: dict[str, dict[str, str]] = {"skip": {}, "pinned": {}}


def _server(
    root: Path,
    name: str,
    configs: dict[str, str],
    requirements: str | None = None,
) -> None:
    """Write a fake resources server's config files, and optionally its requirements, under ``root``."""
    for stem, text in configs.items():
        path = root / name / "configs" / f"{stem}.yaml"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    if requirements is not None:
        (root / name / "requirements.txt").write_text(requirements, encoding="utf-8")


def _agent_config(server: str, *, component: str = "simple_agent", extra: str = "") -> str:
    """Build a config with a resources server and one agent that uses the policy model."""
    return f"""
{server}:
  resources_servers:
    {server}:
      entrypoint: app.py
{extra}
{server}_{component}:
  responses_api_agents:
    {component}:
      entrypoint: app.py
      resources_server:
        type: resources_servers
        name: {server}
      model_server:
        type: responses_api_models
        name: policy_model
"""


def test_discovers_one_pair_per_agent_server(tmp_path: Path) -> None:
    """A config with one agent entry yields one pair with every field filled in."""
    _server(tmp_path, "mcqa", {"mcqa": _agent_config("mcqa")})

    (pair,) = discover_pairs(tmp_path, NO_OVERRIDES)

    assert pair.id == "mcqa.mcqa+mcqa_simple_agent"
    assert pair.agent_component == "simple_agent"
    assert pair.agent_instance == "mcqa_simple_agent"
    assert pair.config == "resources_servers/mcqa/configs/mcqa.yaml"
    assert pair.selector == "mcqa"
    assert pair.model_servers == ()
    assert pair.skip_reason is None


def test_selector_names_the_config_unless_it_shares_the_servers_name(tmp_path: Path) -> None:
    """Gym reads a bare server name as ``<server>.yaml``, so other configs need ``server/stem``."""
    _server(tmp_path, "equivalence_rule", {"lc": _agent_config("lc"), "mc": _agent_config("mc")})
    # One config is not enough to use the bare server name: Gym reads that as <server>.yaml.
    _server(tmp_path, "image_tools", {"image_tools_pivot": _agent_config("pivot")})
    _server(tmp_path, "mcqa", {"mcqa": _agent_config("mcqa")})

    selectors = {pair.config_stem: pair.selector for pair in discover_pairs(tmp_path, NO_OVERRIDES)}

    assert selectors == {
        "lc": "equivalence_rule/lc",
        "mc": "equivalence_rule/mc",
        "image_tools_pivot": "image_tools/image_tools_pivot",
        "mcqa": "mcqa",
    }


def test_judge_model_servers_are_listed_but_the_policy_is_not(tmp_path: Path) -> None:
    """Judge models are collected so the test can point them at the mock; the policy is wired separately."""
    judge = """
      judge_model_server:
        type: responses_api_models
        name: genrm_model
"""
    _server(tmp_path, "abstention", {"abstention": _agent_config("abstention", extra=judge)})

    (pair,) = discover_pairs(tmp_path, NO_OVERRIDES)

    assert pair.model_servers == ("genrm_model",)


def test_configs_without_an_agent_yield_no_pair(tmp_path: Path) -> None:
    """A config that declares only a resources server is not a pair."""
    _server(tmp_path, "lonely", {"lonely": "lonely:\n  resources_servers:\n    lonely:\n      entrypoint: app.py\n"})

    assert discover_pairs(tmp_path, NO_OVERRIDES) == ()


@pytest.mark.parametrize(
    ("component", "extra", "expected"),
    [
        ("opencode_sandboxed_agent", "", "external harness"),
        ("codex_agent", "", "external harness"),
        ("simple_agent", "      num_gpus: 8\n", "local GPUs"),
        ("simple_agent", "      tavily_api_key: abc\n", "third-party"),
        ("simple_agent", "      host: ${oc.env:NEMO_SKILLS_SANDBOX_HOST,127.0.0.1}\n", "code-execution"),
        ("simple_agent", "      token: ${oc.env:SECRET_TOKEN}\n", "SECRET_TOKEN"),
    ],
)
def test_heuristics_skip_pairs_that_cannot_run_here(tmp_path: Path, component: str, extra: str, expected: str) -> None:
    """Each heuristic skips its kind of pair and names the reason."""
    _server(tmp_path, "srv", {"srv": _agent_config("srv", component=component, extra=extra)})

    (pair,) = discover_pairs(tmp_path, NO_OVERRIDES)

    assert pair.skip_reason is not None
    assert expected in pair.skip_reason


def test_a_git_requirement_in_the_server_or_the_agent_skips_the_pair(tmp_path: Path) -> None:
    """A git-URL dependency in either requirements file skips the pair; a plain one does not."""
    root = tmp_path / "resources_servers"
    _server(
        root, "needs_git", {"needs_git": _agent_config("needs_git")}, requirements="pkg @ git+https://x/y.git@abc\n"
    )
    _server(root, "agent_git", {"agent_git": _agent_config("agent_git", component="odd_agent")})
    _server(root, "clean", {"clean": _agent_config("clean")}, requirements="numpy\n")
    agent_requirements = tmp_path / "responses_api_agents" / "odd_agent" / "requirements.txt"
    agent_requirements.parent.mkdir(parents=True)
    agent_requirements.write_text("tool @ git+https://x/z.git@def\n", encoding="utf-8")

    reasons = {pair.resources_server: pair.skip_reason for pair in discover_pairs(root, NO_OVERRIDES)}

    assert "git" in (reasons["needs_git"] or "")
    assert "git" in (reasons["agent_git"] or "")
    assert reasons["clean"] is None


def test_a_sandbox_provider_skips_the_pair(tmp_path: Path) -> None:
    """An agent that starts a sandbox per rollout is skipped."""
    _server(tmp_path, "boxed", {"boxed": _agent_config("boxed", extra="      sandbox_provider: sandbox\n")})

    (pair,) = discover_pairs(tmp_path, NO_OVERRIDES)

    assert pair.skip_reason is not None
    assert "sandbox provider" in pair.skip_reason


def test_an_environment_variable_with_a_default_does_not_skip(tmp_path: Path) -> None:
    """``${oc.env:NAME,default}`` always resolves, so it needs no credential."""
    extra = "      judge_model: ${oc.env:JUDGE_MODEL,some/model}\n"
    _server(tmp_path, "srv", {"srv": _agent_config("srv", extra=extra)})

    (pair,) = discover_pairs(tmp_path, NO_OVERRIDES)

    assert pair.skip_reason is None


def test_a_skip_override_marks_the_pair_skipped(tmp_path: Path) -> None:
    """A ``skip`` override sets the pair's skip reason."""
    _server(tmp_path, "a", {"a": _agent_config("a")})
    overrides = {"skip": {"a.a+a_simple_agent": "needs a live index"}, "pinned": {}}

    (pair,) = discover_pairs(tmp_path, overrides)

    assert pair.skip_reason == "needs a live index"


def test_an_override_for_a_pair_the_release_does_not_declare_is_an_error(tmp_path: Path) -> None:
    """A stale override fails loudly so a Gym upgrade cannot shrink the run unnoticed."""
    _server(tmp_path, "a", {"a": _agent_config("a")})

    with pytest.raises(ValueError, match="does not declare"):
        discover_pairs(tmp_path, {"skip": {"gone.gone+gone_simple_agent": "removed upstream"}, "pinned": {}})


def test_selection_matches_ids_servers_and_agents_and_rejects_typos(tmp_path: Path) -> None:
    """A selection matches IDs, servers, agent instances or components; an unknown value is an error."""
    _server(tmp_path, "a", {"a": _agent_config("a")})
    _server(tmp_path, "b", {"b": _agent_config("b", component="langgraph_agent")})
    pairs = discover_pairs(tmp_path, NO_OVERRIDES)

    assert [pair.resources_server for pair in select_pairs(pairs, "a")] == ["a"]
    assert [pair.resources_server for pair in select_pairs(pairs, "langgraph_agent")] == ["b"]
    assert [pair.resources_server for pair in select_pairs(pairs, "a.a+a_simple_agent,b")] == ["a", "b"]
    assert select_pairs(pairs, "") == pairs
    with pytest.raises(ValueError, match="Unknown matrix selection"):
        select_pairs(pairs, "nope")


def test_the_pinned_tier_is_exactly_the_pinned_pairs(tmp_path: Path) -> None:
    """The pinned tier is the listed pairs only, not whatever else the release declares."""
    _server(tmp_path, "a", {"a": _agent_config("a")})
    _server(tmp_path, "b", {"b": _agent_config("b")})
    _server(tmp_path, "c", {"c": _agent_config("c", component="gymnasium_agent")})
    overrides = {"skip": {}, "pinned": {"b.b+b_simple_agent": "passed", "c.c+c_gymnasium_agent": "passed"}}
    pairs = discover_pairs(tmp_path, overrides)

    # Pairs the release adds later are not picked up, so both sides of an upgrade run the same pairs.
    assert [pair.id for pair in pinned_pairs(pairs, overrides)] == ["b.b+b_simple_agent", "c.c+c_gymnasium_agent"]


def test_a_pinned_pair_that_is_also_skipped_is_an_error(tmp_path: Path) -> None:
    """A pair listed as both pinned and skipped is a contradiction, not a silent drop."""
    _server(tmp_path, "a", {"a": _agent_config("a")})
    overrides = {"skip": {"a.a+a_simple_agent": "no"}, "pinned": {"a.a+a_simple_agent": "passed"}}
    pairs = discover_pairs(tmp_path, overrides)

    with pytest.raises(ValueError, match="both pinned and skipped"):
        pinned_pairs(pairs, overrides)


def test_a_pinned_pair_runs_even_when_a_heuristic_would_skip_it(tmp_path: Path) -> None:
    """A heuristic guess never removes a pinned pair; a real problem shows as a failing job."""
    needs_key = "      exa_api_key: ${oc.env:EXA_API_KEY}\n"
    _server(tmp_path, "a", {"a": _agent_config("a", extra=needs_key)})
    unpinned = discover_pairs(tmp_path, NO_OVERRIDES)
    overrides = {"skip": {}, "pinned": {"a.a+a_simple_agent": "passed"}}
    pinned = discover_pairs(tmp_path, overrides)

    assert unpinned[0].skip_reason
    assert pinned[0].skip_reason is None
    assert pinned_pairs(pinned, overrides) == pinned


def test_an_empty_pinned_set_is_an_error_not_an_empty_run(tmp_path: Path) -> None:
    """An empty pinned list must not let a run pass having tested nothing."""
    _server(tmp_path, "a", {"a": _agent_config("a")})

    with pytest.raises(ValueError, match="pinned set is empty"):
        pairs_for_run(tmp_path, tier="pinned", overrides=NO_OVERRIDES)


def test_a_pinned_pair_the_release_no_longer_declares_is_an_error(tmp_path: Path) -> None:
    """A pinned pair that the release dropped is reported."""
    _server(tmp_path, "a", {"a": _agent_config("a")})
    overrides = {"skip": {}, "pinned": {"gone.gone+gone_simple_agent": "passed"}}

    with pytest.raises(ValueError, match="does not declare"):
        discover_pairs(tmp_path, overrides)


def test_an_explicit_selection_overrides_the_tier(tmp_path: Path) -> None:
    """Naming a pair wins over the tier, and an unknown tier is rejected."""
    _server(tmp_path, "a", {"a": _agent_config("a")})
    _server(tmp_path, "coder", {"coder": _agent_config("coder", component="codex_agent")})

    selected = pairs_for_run(tmp_path, requested="coder", tier="pinned", overrides=NO_OVERRIDES)

    # Naming a pair finds it even though the tier would leave it out, so its skip reason can be read.
    assert [pair.resources_server for pair in selected] == ["coder"]
    assert len(pairs_for_run(tmp_path, tier="all", overrides=NO_OVERRIDES)) == 2
    with pytest.raises(ValueError, match="tier must be"):
        pairs_for_run(tmp_path, tier="some", overrides=NO_OVERRIDES)


def test_the_checked_in_overrides_parse() -> None:
    """The checked-in overrides file has the keys the loader expects."""
    overrides = load_overrides()

    assert set(overrides) == {"skip", "pinned"}
