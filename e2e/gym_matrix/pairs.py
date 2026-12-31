# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Read the agent/resources-server pairs a Gym release declares and choose the ones the matrix runs.

The matrix is a regression check for Gym upgrades, so by default it runs a pinned list of pairs that
are known to pass (``overrides.json``). Every pair the release declares can also be read, for a run
over everything or to spot what a release adds. Reading them is a best guess at which pairs can run in
this CPU-only setup with a mock policy model; the pinned list is the part that has been checked.
"""

from __future__ import annotations

import json
import re
from collections import Counter
from collections.abc import Iterator, Mapping
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

import yaml

#: Checked-in lists of pairs: ``pinned`` pairs always run, ``skip`` pairs never do.
OVERRIDES_PATH = Path(__file__).with_name("overrides.json")

#: The Hydra key of the policy model server. The matrix points it at the platform's mock model.
POLICY_MODEL_SERVER = "policy_model"

#: Agent components that drive an external coding harness, a browser or a desktop, none of which the
#: Gym task image carries. Sandboxed variants are matched by suffix in ``_agent_skip_reason``.
EXTERNAL_HARNESS_AGENTS = frozenset(
    {
        "anyswe_agent",
        "anyterminal_agent",
        "claude_code_agent",
        "cline_agent",
        "codex_agent",
        "harbor_agent",
        "harbor_agent_general",
        "hermes_agent",
        "kilocode_agent",
        "mini_swe_agent",
        "mini_swe_agent_2",
        "openclaw_agent",
        "opencode_agent",
        "osworld_agent",
        "pi_agent",
        "prime_agent",
        "swe_agents",
        "terminus_2_agent",
    }
)

# A config that asks for local accelerators is serving a model of its own.
_GPU_PATTERN = re.compile(r"\b(?:num_gpus|gpus_per_node|tensor_parallel_size|tp_size)\b|local_vllm")

# ``${oc.env:NAME}`` with no default fails to resolve unless the variable is set, and the matrix
# supplies no credentials of its own. A default (``${oc.env:NAME,value}``) always resolves.
_REQUIRED_ENV_PATTERN = re.compile(r"\$\{oc\.env:\s*([A-Za-z_][A-Za-z0-9_]*)\s*\}")

# Keys that hold a credential for a third-party service. The matrix stands in for judge and policy
# models with its mock provider, but it cannot stand in for a search, filing or vendor API.
_EXTERNAL_SERVICE_KEY_PATTERN = re.compile(
    r"^\s*(?:tavily|exa|serper|brave|bing|google|perplexity|sec|anthropic)_api_key\s*:", re.MULTILINE
)

# Resources servers that execute code reach a separate code-execution service through these variables.
_CODE_EXECUTION_SERVICE_PATTERN = re.compile(r"NEMO_SKILLS_SANDBOX_(?:HOST|PORT)")

# An agent configured with this starts a sandbox per rollout through a Gym sandbox provider (Docker or
# OpenSandbox), which the task pod does not have.
_SANDBOX_PROVIDER_PATTERN = re.compile(r"^\s*sandbox_provider:\s*sandbox\b", re.MULTILINE)

# A requirement installed from a git URL needs a ``git`` executable, which the Gym task image does not carry.
_GIT_REQUIREMENT_PATTERN = re.compile(r"git\+")


@dataclass(frozen=True)
class GymMatrixPair:
    """One agent bound to one resources server by a Gym config.

    Attributes:
        resources_server: Resources-server package directory, which also holds the example dataset.
        config_stem: File name of the declaring config, without ``.yaml``.
        agent_instance: Hydra key of the agent server, the name Gym starts and collects rollouts with.
        agent_component: Agent implementation under ``responses_api_agents`` that the instance configures.
        config: Gym config path relative to the Gym package, as ``gym env start --config`` takes it.
        selector: Value for the target's ``resources_server``. Gym takes a bare ``server`` to mean the
            config named ``server.yaml``, so any other config is named as ``server/stem``.
        model_servers: Model servers other than the policy that the config references, such as judges.
        skip_reason: Why this pair is not run, if it is not: a heuristic guess or a ``skip`` override.
    """

    resources_server: str
    config_stem: str
    agent_instance: str
    agent_component: str
    config: str
    selector: str
    model_servers: tuple[str, ...] = ()
    skip_reason: str | None = None

    @property
    def id(self) -> str:
        """The stable pytest ID and command-line filter value for this pair."""
        return f"{self.resources_server}.{self.config_stem}+{self.agent_instance}"


def _walk(node: Any) -> Iterator[Any]:
    """Yield every mapping and list nested in a parsed config, including the root."""
    yield node
    if isinstance(node, Mapping):
        for value in node.values():
            yield from _walk(value)
    elif isinstance(node, list):
        for value in node:
            yield from _walk(value)


def _referenced_model_servers(config: Mapping[str, Any]) -> tuple[str, ...]:
    """Name every model server the config references, apart from the policy."""
    names = {
        node["name"]
        for node in _walk(config)
        if isinstance(node, Mapping)
        and node.get("type") == "responses_api_models"
        and isinstance(node.get("name"), str)
    }
    return tuple(sorted(names - {POLICY_MODEL_SERVER}))


def _agent_skip_reason(component: str) -> str | None:
    """Explain why an agent that needs an external harness or sandbox cannot run, or return None."""
    if component in EXTERNAL_HARNESS_AGENTS or component.endswith("_sandboxed_agent"):
        return f"agent {component!r} drives an external harness, browser or sandbox the task image does not carry"
    return None


def _config_skip_reason(config_text: str) -> str | None:
    """Explain why a config that needs GPUs, credentials or other services cannot run, or return None."""
    if _GPU_PATTERN.search(config_text):
        return "config serves a model on local GPUs"
    if _EXTERNAL_SERVICE_KEY_PATTERN.search(config_text):
        return "config calls a third-party search or vendor API the matrix has no credentials for"
    if _CODE_EXECUTION_SERVICE_PATTERN.search(config_text):
        return "config needs a separate code-execution service"
    if _SANDBOX_PROVIDER_PATTERN.search(config_text):
        return "agent starts a sandbox per rollout through a Gym sandbox provider the task pod does not have"
    required = sorted(set(_REQUIRED_ENV_PATTERN.findall(config_text)))
    if required:
        return f"config needs environment variable(s) the matrix does not set: {', '.join(required)}"
    return None


def _git_requirement_skip_reason(*requirements: Path) -> str | None:
    """Explain why a server or agent that installs a dependency from a git URL cannot run, or return None."""
    for path in requirements:
        if path.is_file() and _GIT_REQUIREMENT_PATTERN.search(path.read_text(encoding="utf-8")):
            return "a dependency installs from a git URL, and the task image has no git executable"
    return None


def load_overrides(path: Path = OVERRIDES_PATH) -> dict[str, dict[str, str]]:
    """Read the checked-in overrides, each mapping a pair ID to the reason for the entry.

    ``pinned`` pairs are the regression set and always run. ``skip`` pairs never run.
    """
    raw = json.loads(path.read_text(encoding="utf-8"))
    return {key: dict(raw.get(key, {})) for key in ("pinned", "skip")}


def discover_pairs(
    root: Path,
    overrides: Mapping[str, Mapping[str, str]] | None = None,
) -> tuple[GymMatrixPair, ...]:
    """Read every agent/resources-server pair declared under ``root``/<resources server>/configs.

    Args:
        root: The Gym package's ``resources_servers`` directory.
        overrides: Pinned and skipped pair IDs; the checked-in ``overrides.json`` by default.

    Raises:
        ValueError: Two pairs share an ID, or an override names no discovered pair.
    """
    overrides = load_overrides() if overrides is None else overrides
    pinned, skipped = overrides.get("pinned", {}), overrides.get("skip", {})
    # Agent packages sit beside the resources servers in the Gym package; their requirements may be absent.
    agents_root = root.parent / "responses_api_agents"

    pairs: list[GymMatrixPair] = []
    for server_dir in sorted(path for path in root.iterdir() if path.is_dir()):
        for config_path in sorted((server_dir / "configs").glob("*.yaml")):
            text = config_path.read_text(encoding="utf-8")
            parsed = yaml.safe_load(text) or {}
            config_skip = _config_skip_reason(text)
            for instance, body in parsed.items():
                # A pair is an agent server entry that configures exactly one agent implementation.
                agents = body.get("responses_api_agents") if isinstance(body, Mapping) else None
                if not isinstance(agents, Mapping) or len(agents) != 1:
                    continue
                (component,) = agents
                is_only_config = config_path.stem == server_dir.name
                pairs.append(
                    GymMatrixPair(
                        resources_server=server_dir.name,
                        config_stem=config_path.stem,
                        agent_instance=instance,
                        agent_component=component,
                        config=f"resources_servers/{server_dir.name}/configs/{config_path.name}",
                        selector=server_dir.name if is_only_config else f"{server_dir.name}/{config_path.stem}",
                        model_servers=_referenced_model_servers(parsed),
                        skip_reason=_agent_skip_reason(component)
                        or config_skip
                        or _git_requirement_skip_reason(
                            server_dir / "requirements.txt",
                            agents_root / component / "requirements.txt",
                        ),
                    )
                )

    duplicates = sorted(pair_id for pair_id, count in Counter(pair.id for pair in pairs).items() if count > 1)
    if duplicates:
        raise ValueError(f"{root} declares duplicate pair IDs: {duplicates}")

    # An override for a pair that no longer exists is reported, so a Gym upgrade cannot shrink the run unnoticed.
    stale = sorted((set(pinned) | set(skipped)) - {pair.id for pair in pairs})
    if stale:
        raise ValueError(f"the overrides name pairs this Gym release does not declare: {stale}")

    return tuple(_apply_overrides(pair, pinned=pair.id in pinned, skip=skipped.get(pair.id)) for pair in pairs)


def _apply_overrides(pair: GymMatrixPair, *, pinned: bool, skip: str | None) -> GymMatrixPair:
    """Apply the overrides to a pair: a ``skip`` entry wins, and a pinned pair runs despite a heuristic skip."""
    if skip:
        return replace(pair, skip_reason=skip)
    # A release that makes a pinned pair unrunnable, say by starting to need a sandbox or an API key, must
    # show up as a failing job, not drop the pair from the run.
    if pinned:
        return replace(pair, skip_reason=None)
    return pair


def pinned_pairs(
    pairs: tuple[GymMatrixPair, ...],
    overrides: Mapping[str, Mapping[str, str]] | None = None,
) -> tuple[GymMatrixPair, ...]:
    """Return the pinned regression set: the pairs listed under ``pinned`` in the overrides.

    The list is checked in instead of derived from the release, because a derived set shifts whenever Gym
    adds or renames a pair, and a regression check needs the same pairs before and after an upgrade.

    Raises:
        ValueError: A pair is both pinned and skipped, which would shrink the run.
    """
    overrides = load_overrides() if overrides is None else overrides
    pinned = set(overrides.get("pinned", {}))
    chosen = tuple(pair for pair in pairs if pair.id in pinned)
    skipped = sorted(pair.id for pair in chosen if pair.skip_reason)
    if skipped:
        raise ValueError(f"pairs are both pinned and skipped; remove one of the entries: {skipped}")
    return chosen


def pairs_for_run(
    root: Path,
    *,
    requested: str = "",
    tier: str = "pinned",
    overrides: Mapping[str, Mapping[str, str]] | None = None,
) -> tuple[GymMatrixPair, ...]:
    """Resolve the pairs one run covers: an explicit selection wins, otherwise the tier decides.

    Args:
        root: The Gym package's ``resources_servers`` directory.
        requested: Comma-separated selection, as ``select_pairs`` takes it. Searches every pair, skipped
            ones included, so a pair can be named to see why it is skipped.
        tier: ``pinned`` for the pinned set, ``all`` for every declared pair; pairs that are skipped are
            still returned, and the test reports them as skipped.
        overrides: Pinned and skipped pair IDs; the checked-in ``overrides.json`` by default.
    """
    if tier not in ("pinned", "all"):
        raise ValueError(f"tier must be 'pinned' or 'all', not {tier!r}")
    overrides = load_overrides() if overrides is None else overrides
    pairs = discover_pairs(root, overrides)
    if requested.strip():
        return select_pairs(pairs, requested)
    if tier == "all":
        return pairs
    pinned = pinned_pairs(pairs, overrides)
    if not pinned:
        raise ValueError("the pinned set is empty; list pairs under 'pinned' in the overrides or use tier 'all'")
    return pinned


def select_pairs(pairs: tuple[GymMatrixPair, ...], requested: str) -> tuple[GymMatrixPair, ...]:
    """Narrow ``pairs`` to those matching a comma-separated list of IDs, resources servers or agents.

    Raises:
        ValueError: A requested value matches no pair, so a typo cannot silently run nothing.
    """
    wanted = {value.strip() for value in requested.split(",") if value.strip()}
    if not wanted:
        return pairs

    def names(pair: GymMatrixPair) -> set[str]:
        """Every value a selection can use to name this pair."""
        return {pair.id, pair.resources_server, pair.agent_instance, pair.agent_component}

    valid = set().union(*(names(pair) for pair in pairs)) if pairs else set()
    unknown = wanted - valid
    if unknown:
        raise ValueError(f"Unknown matrix selection {sorted(unknown)}; pair IDs look like {pairs[0].id!r}")
    return tuple(pair for pair in pairs if wanted & names(pair))
