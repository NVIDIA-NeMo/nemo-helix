# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""One policy call, graded by the agent itself rather than a resources server."""

from greeting_extra import normalize  # ty: ignore[unresolved-import]
from nemo_gym.base_resources_server import BaseRunRequest, BaseVerifyResponse  # ty: ignore[unresolved-import]
from nemo_gym.base_responses_api_agent import (  # ty: ignore[unresolved-import]
    BaseResponsesAPIAgentConfig,
    SimpleResponsesAPIAgent,
)
from nemo_gym.config_types import ModelServerRef  # ty: ignore[unresolved-import]
from nemo_gym.openai_utils import (  # ty: ignore[unresolved-import]
    NeMoGymResponse,
    NeMoGymResponseCreateParamsNonStreaming,
)
from nemo_gym.server_utils import get_response_json, raise_for_status  # ty: ignore[unresolved-import]


class Config(BaseResponsesAPIAgentConfig):
    model_server: ModelServerRef


class GreetingRequest(BaseRunRequest):
    expected_greeting: str


class SelfScoringAgent(SimpleResponsesAPIAgent):
    ray_enabled = False
    config: Config

    async def responses(self, body: NeMoGymResponseCreateParamsNonStreaming) -> NeMoGymResponse:
        result = await self.server_client.post(
            server_name=self.config.model_server.name, url_path="/v1/responses", json=body
        )
        await raise_for_status(result)
        return NeMoGymResponse.model_validate(await get_response_json(result))

    async def run(self, body: GreetingRequest) -> BaseVerifyResponse:
        reply = await self.responses(body.responses_create_params)
        return BaseVerifyResponse(
            responses_create_params=body.responses_create_params,
            response=reply,
            reward=float(normalize(reply.output_text) == normalize(body.expected_greeting)),
        )


if __name__ == "__main__":
    SelfScoringAgent.run_webserver()
