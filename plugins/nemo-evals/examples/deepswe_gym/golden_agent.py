# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Model-free DeepSWE agent staged in the environment FileSet."""

from typing import Any

from fastapi import FastAPI
from nemo_gym.client import get_response_json, raise_for_status
from nemo_gym.config import ResourcesServerRef
from nemo_gym.config.config_types import BaseRunServerInstanceConfig
from nemo_gym.server_runtime import SimpleServer
from nemo_gym.utils import is_nemo_gym_fastapi_entrypoint


class GoldenConfig(BaseRunServerInstanceConfig):
    resources_server: ResourcesServerRef


class GoldenAgent(SimpleServer):
    config: GoldenConfig

    def setup_webserver(self) -> FastAPI:
        app = FastAPI()
        app.post("/run")(self.run)
        return app

    async def run(self, row: dict[str, Any]):
        # Same empty Responses envelope as DeepSWE validate_golden.py. Never accept a
        # pre-existing session or a caller-provided patch for a golden verification.
        request = {key: row[key] for key in ("task_id", "image", "responses_create_params", "verifier_metadata")}
        request["response"] = {
            "output": [],
            "id": "deepswe-golden",
            "created_at": 0,
            "model": "golden",
            "object": "response",
            "parallel_tool_calls": False,
            "tool_choice": "auto",
            "tools": [],
        }
        response = await self.server_client.post(
            server_name=self.config.resources_server.name,
            url_path="/verify",
            json=request,
            _max_num_tries=1,
            _resend_after_disconnect=False,
            allow_redirects=False,
        )
        await raise_for_status(response)
        return await get_response_json(response)


if __name__ == "__main__":
    GoldenAgent.run_webserver()
elif is_nemo_gym_fastapi_entrypoint(__file__):
    app = GoldenAgent.run_webserver()
