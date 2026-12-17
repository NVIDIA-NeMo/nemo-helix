# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""``MASTER_ADDR`` may be an IP or a DNS name, and Ray always gets an IP."""

from __future__ import annotations

import socket

import pytest
from nhx.rl.tasks.training.backends.nemo_rl import ray_bootstrap
from nhx.rl.tasks.training.backends.nemo_rl.ray_bootstrap import create_bootstrap_from_env, resolve_master_addr


def test_resolution_waits_for_the_leader_name_to_appear(monkeypatch: pytest.MonkeyPatch) -> None:
    attempts: list[str] = []

    def getaddrinfo(name: str, port: None) -> list:
        attempts.append(name)
        if len(attempts) < 3:
            raise socket.gaierror(socket.EAI_NONAME, "Name or service not known")
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("10.1.2.3", 0))]

    monkeypatch.setattr(ray_bootstrap, "getaddrinfo", getaddrinfo)
    monkeypatch.setattr(ray_bootstrap, "_pause", lambda _: None)

    assert resolve_master_addr("job-0.job.helix.svc") == "10.1.2.3"
    assert len(attempts) == 3


@pytest.mark.parametrize("addr", ["10.0.0.7", "fd00::7"])
def test_an_ip_address_resolves_to_itself(addr: str) -> None:
    assert resolve_master_addr(addr) == addr


def test_bootstrap_resolves_the_master_addr_the_jobs_service_sets(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MASTER_ADDR", "job-0.job.helix.svc")
    monkeypatch.setattr(ray_bootstrap, "resolve_master_addr", lambda _: "10.1.2.3")

    assert create_bootstrap_from_env().master_addr == "10.1.2.3"
