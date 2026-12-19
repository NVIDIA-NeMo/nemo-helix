# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Read only selected built-in Gym examples with the task image's isolated Python."""

import json
import sys
from importlib.metadata import distribution
from pathlib import Path

import yaml


def read_case(root: Path, case: dict) -> dict:
    config = yaml.safe_load((root / case["config"]).read_bytes())
    instance = case["instance"]
    agents = config[instance]["responses_api_agents"]
    (component,) = agents
    agent = agents[component]
    resource = case["resource"]
    assert agent["resources_server"]["name"] == resource
    assert case["server"] in config[resource]["resources_servers"]
    relays = [
        (key, env)
        for value in config.values()
        if isinstance(value, dict)
        for key, env in value.get("environment_servers", {}).items()
        if env.get("agent_server", {}).get("name") == instance
    ]
    ((relay, env),) = relays
    if relay != "legacy_agent":
        assert env["resources_server"]["name"] == resource
    for alias in case["models"]:
        assert alias not in config, f"Already configured model: {alias}"
    examples = [item["jsonl_fpath"] for item in agent.get("datasets", []) if item.get("type") == "example"]
    if not examples and case["server"] == "multichallenge":
        examples = ["resources_servers/multichallenge/data/example.jsonl"]
    (dataset,) = examples
    path = (root / dataset).resolve()
    assert path.is_relative_to(root / "resources_servers" / case["server"])
    with path.open("rb") as stream:
        line = next(row for row in stream if row.strip())
    assert len(line) < 1_000_000
    return dict(component=component, relay=relay, dataset=dataset, row=line.rstrip(b"\r\n").decode())


if __name__ == "__main__":
    gym = distribution("nemo-gym")
    source = json.loads(gym.read_text("direct_url.json") or "{}")
    revision = source.get("vcs_info", {}).get("commit_id", gym.version)
    root = Path(str(gym.locate_file(""))).resolve()
    cases = json.loads(sys.argv[1]) if len(sys.argv) > 1 else json.load(sys.stdin)
    print(json.dumps(dict(revision=revision, cases={key: read_case(root, case) for key, case in cases.items()})))
