# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Ownership and concurrency bookkeeping for live episodes."""

import asyncio
import secrets
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field

from sandboxed_gym.errors import BrokerRequestError
from sandboxed_gym.wire import BrokerErrorCode


def _unknown_episode(episode_id: str) -> BrokerRequestError:
    return BrokerRequestError(
        BrokerErrorCode.EPISODE_NOT_FOUND,
        f"unknown episode: {episode_id}",
        status_code=404,
    )


@dataclass
class _Closing:
    """An episode whose slot is already free. ``backend_id`` is ``None`` once its teardown is confirmed."""

    backend_id: str | None
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)


class EpisodeRegistry:
    """Maps broker-owned opaque handles to backend ids, and caps how many exist at once.

    Handles are opaque on purpose: the untrusted caller never learns a backend-native sandbox id,
    so a leaked handle is useless against any backend API, and every route resolves through this
    map rather than trusting an id off the wire.
    """

    def __init__(self, *, max_concurrent: int) -> None:
        self._max_concurrent = max_concurrent
        self._lock = asyncio.Lock()
        # ``None`` marks a reserved-but-not-yet-created episode; it holds a concurrency slot but
        # cannot be resolved by any route.
        self._backend_ids: dict[str, str | None] = {}
        self._closing: dict[str, _Closing] = {}

    async def reserve(self) -> str:
        """Claim a concurrency slot and return a new opaque episode id.

        Raises:
            BrokerRequestError: If the job already holds the maximum number of episodes.
        """
        async with self._lock:
            if len(self._backend_ids) >= self._max_concurrent:
                raise BrokerRequestError(
                    BrokerErrorCode.QUOTA_EXCEEDED,
                    f"job already holds the maximum of {self._max_concurrent} concurrent episodes",
                    status_code=429,
                )
            episode_id = f"ep_{secrets.token_urlsafe(16)}"
            self._backend_ids[episode_id] = None
            return episode_id

    async def bind(self, episode_id: str, backend_id: str) -> None:
        """Attach a created backend id to a reserved episode id."""
        async with self._lock:
            self._backend_ids[episode_id] = backend_id

    async def release(self, episode_id: str) -> str | None:
        """Drop an episode and free its slot, returning its backend id if it had one."""
        async with self._lock:
            return self._backend_ids.pop(episode_id, None)

    @asynccontextmanager
    async def closing(self, episode_id: str) -> AsyncGenerator[str | None]:
        """Free an episode's slot and yield the backend id to tear down, or ``None`` if that is already done.

        Leaving the block normally confirms the teardown. If it raises, the next close gets the backend id
        again. The slot stays free either way, so a teardown that keeps failing cannot use up the job's budget.

        Raises:
            BrokerRequestError: If this broker never created the episode.
        """
        async with self._lock:
            closing = self._closing.get(episode_id)
            if closing is None:
                backend_id = self._backend_ids.pop(episode_id, None)
                if backend_id is None:
                    raise _unknown_episode(episode_id)
                closing = self._closing[episode_id] = _Closing(backend_id)
        async with closing.lock:
            yield closing.backend_id
            closing.backend_id = None

    async def resolve(self, episode_id: str) -> str:
        """Return the backend id for an episode this broker owns.

        Raises:
            BrokerRequestError: If the handle is unknown or not yet created.
        """
        async with self._lock:
            backend_id = self._backend_ids.get(episode_id)
        if backend_id is None:
            raise _unknown_episode(episode_id)
        return backend_id

    async def drain(self) -> list[str]:
        """Empty the registry and return every backend id it held, for teardown."""
        async with self._lock:
            backend_ids = [backend_id for backend_id in self._backend_ids.values() if backend_id is not None]
            self._backend_ids.clear()
            return backend_ids

    async def size(self) -> int:
        """Return how many episodes currently hold a slot."""
        async with self._lock:
            return len(self._backend_ids)
