# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""A bounded, single-worker relay for model-free golden verification."""

import asyncio
from typing import Annotated, Any

from annotated_types import Interval
from fastapi import FastAPI, HTTPException
from nemo_gym.client import get_response_json, raise_for_status
from nemo_gym.config import AgentServerRef
from nemo_gym.config.config_types import BaseRunServerInstanceConfig
from nemo_gym.server_runtime import SimpleServer
from nemo_gym.utils import is_nemo_gym_fastapi_entrypoint
from pydantic import PositiveFloat


class RelayConfig(BaseRunServerInstanceConfig):
    agent_server: AgentServerRef
    max_concurrent_episodes: Annotated[int, Interval(ge=1)]
    queue_timeout_seconds: PositiveFloat
    default_episode_timeout_seconds: PositiveFloat
    cleanup_timeout_seconds: PositiveFloat


class GoldenRelay(SimpleServer):
    config: RelayConfig

    def setup_webserver(self) -> FastAPI:
        app = FastAPI()
        slots = asyncio.Semaphore(self.config.max_concurrent_episodes)

        @app.post("/run")
        async def run(row: dict[str, Any]):
            try:
                async with asyncio.timeout(self.config.queue_timeout_seconds):
                    await slots.acquire()
            except TimeoutError as error:
                raise HTTPException(503, "Golden queue timeout") from error
            # An ambiguous /run delivery can leave a verifier running. Retire
            # that slot for this collection instead of starting another episode.
            episode = asyncio.create_task(self.forward(row))
            try:
                async with asyncio.timeout(self.config.default_episode_timeout_seconds):
                    result = await asyncio.shield(episode)
            finally:
                if not episode.done():
                    episode.cancel()
                    await asyncio.wait({episode}, timeout=self.config.cleanup_timeout_seconds)
            slots.release()
            return result

        return app

    async def forward(self, row):
        response = await self.server_client.post(
            server_name=self.config.agent_server.name,
            url_path="/run",
            json=row,
            _max_num_tries=1,
            _resend_after_disconnect=False,
            allow_redirects=False,
        )
        await raise_for_status(response)
        return await get_response_json(response)


if __name__ == "__main__":
    GoldenRelay.run_webserver()
elif is_nemo_gym_fastapi_entrypoint(__file__):
    app = GoldenRelay.run_webserver()
