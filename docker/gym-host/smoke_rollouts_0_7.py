# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Run the host's reply handling against the Gym 0.7 collector in the image, without a deployment."""

import asyncio
import json
import os
import sys
from pathlib import Path

# Gym and OmegaConf are supplied by the image only.
from nemo_gym.rollout_collection import RolloutCollectionHelper  # ty: ignore[unresolved-import]
from omegaconf import OmegaConf  # ty: ignore[unresolved-import]
from sandboxed_gym.runtime import gym_host_runtime as host

FIXTURES = Path(os.environ.get("GYM_FIXTURES", "packages/sandboxed_gym/tests/fixtures"))
CASES = json.loads((FIXTURES / "flat_replies.json").read_text())


class Response:
    ok = True
    status = 200
    headers = {}

    def __init__(self, reply):
        self.reply = reply

    async def read(self):
        return self.reply if isinstance(self.reply, bytes) else json.dumps(self.reply).encode()

    def release(self):
        pass


class Transport:
    global_config_dict = OmegaConf.create(
        {
            "agent": {"responses_api_agents": {"simple_agent": {}}},
            "env": {
                "environment_servers": {
                    "legacy_agent": {"agent_server": {"type": "responses_api_agents", "name": "agent"}}
                }
            },
        }
    )

    async def post(self, *, json, **kwargs):
        case = CASES[int(json["responses_create_params"]["input"])]
        return Response(case["raw_body"].encode() if "raw_body" in case else case["reply"])


class Collector(RolloutCollectionHelper):
    def setup_server_client(self, head_server_config=None):
        return Transport()


def main():
    host._GYM_0_7 = host._is_gym_0_7(host._gym_package_dir(sys.path))
    assert host._GYM_0_7, "This image's Gym is not a 0.7 release"
    rows = [
        {"responses_create_params": {"input": str(index)}, "agent_ref": {"name": "agent"}}
        for index in range(len(CASES))
    ]
    results = asyncio.run(host._collect_rollout_results(rows, None, Collector(), route_failures_to_sidecar=True))
    assert len(results) == len(CASES)
    for index, (case, result) in enumerate(zip(CASES, results, strict=True)):
        if "raw_body" in case:
            # The one reply that is not JSON fails its own rollout and leaves the others alone.
            assert result["_ng_failure_class"], result
        elif not isinstance(case["reply"], dict):
            assert result["_ng_failure_class"] == "environment_protocol_violation", (case, result)
        elif case["reply"].get("_ng_no_persist") and case["reply"].get("_ng_failure_class") is None:
            assert result["_ng_failure_class"] == "skipped" and "reward" not in result, (case, result)
        else:
            # Gym 0.7 checks nothing else in a reply, so the host returns it as it came.
            assert "reward" not in case["reply"] or result["reward"] == case["reply"]["reward"], (case, result)
        assert result["_ng_task_index"] == index and result[host.GYM_0_7_RESULT_KEY] is True, result


if __name__ == "__main__":
    main()
