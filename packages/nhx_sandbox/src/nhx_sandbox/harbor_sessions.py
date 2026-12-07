# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Helpers for Harbor session IDs, shared by the Harbor environments in this package.

Kept separate so one environment can use them without importing another's SDK.
"""

from __future__ import annotations

__all__ = ["sandbox_role"]


def sandbox_role(session_id: str, trial_name: str) -> str:
    """Return ``agent`` or ``verifier`` for a sandbox, from the session ID Harbor gave it.

    Harbor doesn't pass the role to the environment, and names the agent's session differently by
    release: exactly the trial name on 0.13.2, exactly ``<trial>__env`` on 0.20. A separate
    verifier's session is ``<trial>__verifier__<key>`` on both, shortened to end in a hash when too
    long. The trial name can itself contain ``__verifier__``, so only an exact match identifies the
    agent.
    """
    return "agent" if session_id in (trial_name, f"{trial_name}__env") else "verifier"
