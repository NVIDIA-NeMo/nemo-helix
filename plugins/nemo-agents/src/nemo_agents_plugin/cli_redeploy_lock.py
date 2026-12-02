# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Keep the CLI's redeploy lock alive across prompts, uploads, and polling."""

import logging
from functools import partial
from threading import Event, Thread
from time import monotonic, time

import click
import httpx
from nemo_agents_plugin.entities import REDEPLOY_LOCK_TTL_SECONDS
from nemo_helix_plugin.agents.client import AgentsClient
from nemo_helix_plugin.client.types import RetryPolicy

logger = logging.getLogger(__name__)
_RENEW_INTERVAL_SECONDS = 20


def lease_timestamp() -> tuple[float, float]:
    # The monotonic clock can pause during system suspend; wall time includes it.
    return monotonic(), time()


class RedeployLockLost(click.ClickException):
    def __init__(self) -> None:
        super().__init__("Could not confirm ownership of the redeploy lock. Redeploy stopped.")


class RedeployLease:
    def __init__(
        self, client: AgentsClient, workspace: str, name: str, lock_id: str, started: tuple[float, float]
    ) -> None:
        heartbeat = client.with_options(timeout=_RENEW_INTERVAL_SECONDS, retry=RetryPolicy(max_retries=0))
        self._renew_lock = partial(heartbeat.renew_redeploy_lock, workspace=workspace, name=name, lock_id=lock_id)
        self._confirmed_at: tuple[float, float] | None = started
        self._stop = Event()
        # All Agents and Files clients in this command share the HTTP transport.
        # Check every attempt, including file uploads, retries, and rollback.
        self._hooks = client.http_client.event_hooks["request"]
        self._hooks.append(self._before_request)
        self._thread = Thread(target=self._renew, daemon=True, name="redeploy-lock")
        self._thread.start()

    def _check(self) -> None:
        confirmed = self._confirmed_at
        if confirmed is not None:
            steady, wall = confirmed
            age = max(monotonic() - steady, time() - wall)
            if age < REDEPLOY_LOCK_TTL_SECONDS - _RENEW_INTERVAL_SECONDS:
                return
        raise RedeployLockLost()

    def _before_request(self, request: httpx.Request) -> None:
        self._check()

    def _renew(self) -> None:
        try:
            while not self._stop.wait(_RENEW_INTERVAL_SECONDS):
                started = lease_timestamp()
                self._renew_lock()
                self._check()
                self._confirmed_at = started
        except Exception:
            self._confirmed_at = None
            logger.debug("Redeploy lock renewal failed", exc_info=True)

    def stop(self) -> None:
        self._stop.set()
        self._thread.join(timeout=_RENEW_INTERVAL_SECONDS)
        self._hooks.remove(self._before_request)
        if self._thread.is_alive():
            raise RedeployLockLost()
        self._check()
