# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0
# /// script
# requires-python = ">=3.11,<3.14"
# dependencies = ["nemo-fabric-adapters-deepagents[full]==0.8.0a20261209"]
# [tool.uv]
# override-dependencies = ["nemo-relay==1.0.0rc6"]
# ///

"""Produce two real managed ATIF exports without a model service. Run via `uv run --script`."""

import asyncio
import json
import os
import sys
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

from nemo_fabric_adapter_contract.models import AgentConfig, AgentRunRequest, AgentRunStatus, RuntimeContext
from nemo_fabric_adapters.deepagents import adapter
from openai import NotFoundError


async def run(output: Path, base_url: str, recover: bool) -> None:
    output.mkdir()
    config_path = output / "relay.json"
    config_path.write_text(json.dumps({"relay": {"config": {"version": 4, "atif": {"enabled": True}}}}))
    os.environ["FABRIC_RELAY_CONFIG_PATH"] = str(config_path)
    os.environ["PROBE_MODEL_KEY"] = "unused"  # Only sent to the test's loopback HTTP server.
    config = AgentConfig.from_mapping(
        {
            "harness": {"settings": {}},
            "models": {
                "default": {
                    "provider": "openai",
                    "model": "missing-model",
                    "base_url": base_url,
                    "api_key_env": "PROBE_MODEL_KEY",
                }
            },
        }
    )
    context = RuntimeContext.from_mapping(
        {
            "runtime_id": "probe",
            "invocation_id": "probe",
            "request_id": str(uuid4()),
            "environment": {
                "environment_id": "test",
                "provider": "test",
                "control_location": "in_env_control",
                "workspace": str(output),
                "ownership": "caller_owned",
            },
            "artifacts": {},
            "telemetry": {"relay_enabled": True, "metadata": {"telemetry_providers": ["relay"]}},
        }
    )

    invoke_graph = adapter.invoke_compiled_agent

    async def invoke_with_fallback(*args, **kwargs):
        try:
            return await invoke_graph(*args, **kwargs)
        except NotFoundError:
            if not recover:
                raise
            fallback = {"type": "ai", "content": "local fallback"}
            return {"messages": [fallback]}, [], [fallback]

    runtime = adapter.DeepAgentsRuntime()
    await runtime.start({"config": config, "base_dir": str(output), "runtime_context": context.to_mapping()})
    try:
        with patch.object(adapter, "invoke_compiled_agent", invoke_with_fallback):
            result = await runtime.invoke(AgentRunRequest.from_mapping({"input": "hello"}), context)
        assert result.status == (AgentRunStatus.SUCCEEDED if recover else AgentRunStatus.FAILED), result
        assert not result.output["telemetry"].get("degraded"), result.output
    finally:
        await runtime.stop()


async def main(directory: Path, base_url: str) -> None:
    await run(directory / "failed", base_url, recover=False)
    await run(directory / "recovered", base_url, recover=True)


if __name__ == "__main__":
    asyncio.run(main(Path(sys.argv[1]).resolve(), sys.argv[2]))
