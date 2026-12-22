# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0


"""Bind private model paths to the Pod addresses resolved by the trusted OpenSandbox client."""

import re
from ipaddress import ip_address
from threading import Lock

from sandboxed_gym.egress import EgressAllowlist, EgressPolicy, build_egress_policy


def pod_ip(value: str) -> str:
    ip = ip_address(value)
    if (
        ip.is_loopback
        or ip.is_multicast
        or ip.is_link_local
        or ip.is_unspecified
        or ip.is_reserved
        or not ip.is_private
        or "%" in value
    ):
        raise ValueError("Expected a private Pod IP")
    return str(ip)


async def sandbox_address(sandbox) -> str:
    # get_endpoint honors use_server_proxy. Query the server for the direct address
    # once without changing the SDK connection or ever sending credentials to that IP.
    endpoint = await sandbox._sandbox_service.get_sandbox_endpoint(sandbox.id, 21001, False)
    host, _, port = endpoint.endpoint.rpartition(":")
    if port != "21001" or not host:
        raise ValueError("Missing direct OpenSandbox endpoint")
    return pod_ip(host.removeprefix("[").removesuffix("]"))


class ModelRoutes:
    """One host and a single dispatch per task image. Never reassign a retired route."""

    def __init__(self):
        self._lock = Lock()
        self._policies: dict[str, EgressPolicy] = {}
        self._pending: dict[str, str] = {}
        self._started = False
        self._active: dict[str, tuple[str, str]] = {}
        self._host: str | None = None

    def bind_host(self, address: str):
        host = pod_ip(address)
        with self._lock:
            if self._host is not None:
                raise ValueError("Host already bound")
            self._host = host
            self._policies = {
                role: build_egress_policy(EgressAllowlist(targets=targets, resolver_addresses=()))
                for role, targets in (("agent", (host,)), ("verifier", ()))
            }

    def policy(self, role: str | None) -> EgressPolicy:
        with self._lock:
            if not role or role not in self._policies:
                raise ValueError("Missing trusted role or verified host")
            return self._policies[role]

    def register(self, routes: dict[str, str]):
        with self._lock:
            if (
                self._started
                or self._host is None
                or not routes
                or len(set(routes.values())) != len(routes)
                or any(not image or not re.fullmatch("[0-9a-f]{32}", key) for image, key in routes.items())
            ):
                raise ValueError("Invalid rollout registration")
            self._started = True
            self._pending = routes.copy()

    def activate(self, episode: str, image: str, address: str):
        ip = pod_ip(address)
        with self._lock:
            if (
                not episode
                or episode in self._active
                or image not in self._pending
                or ip == self._host
                or any(source == ip for _, source in self._active.values())
            ):
                raise ValueError("Unmatched agent address or identity")
            self._active[episode] = (self._pending.pop(image), ip)

    def allows(self, key: str, address: str) -> bool:
        with self._lock:
            return (key, address) in self._active.values()

    def retire(self, episode: str):
        with self._lock:
            self._active.pop(episode, None)
