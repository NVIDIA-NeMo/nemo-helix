# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Setup every trial's sandbox gets, whichever sandbox service runs it.

A taskset run's trials run in one of two Harbor environments: the OpenSandbox one or the sandbox backend one. Each
extends a different nhx-sandbox environment, so instead of a shared base class they share the helpers here:

- sizing a sandbox the way submit checked it;
- capping how many threads programs start;
- making commands trust the inference gateway's CA.
"""

from __future__ import annotations

import logging
from typing import Any

from nemo_evals.harbor.remote.resources import effective_resources
from nhx_sandbox.harbor_sessions import sandbox_role
from nhx_sandbox.trusted_ca import TRUST_CA_SCRIPT, TrustedCaPaths

logger = logging.getLogger(__name__)

# Under /tmp because a non-root image's commands can't write /etc, even when asked to run as root.
TLS_DIR = "/tmp/nemo-helix-tls"
_TLS = TrustedCaPaths(TLS_DIR)
GATEWAY_CA = _TLS.ca
CA_BUNDLE = _TLS.ca_bundle
REQUESTS_CA_BUNDLE = _TLS.requests_ca_bundle
CURL_CA_BUNDLE = _TLS.curl_ca_bundle
NODE_EXTRA_CA_CERTS = _TLS.node_extra_ca_certs
TRUST_GATEWAY_CA_SCRIPT = TRUST_CA_SCRIPT
#: The script's environment: where it finds the gateway CA and where it writes each bundle.
TRUST_GATEWAY_CA_ENV = _TLS.script_env()
#: The environment every later command gets once the gateway CA is trusted, so each TLS library finds its bundle.
TRUSTED_CA_ENV = _TLS.trusted_env()
#: Logged when the image has no CA bundle of its own, so the sandbox can only reach the gateway over HTTPS.
NO_SYSTEM_CA_BUNDLE = (
    "%s's sandbox image has no CA bundle, so it trusts only the gateway CA. Install ca-certificates in the image so "
    "it can reach other HTTPS hosts."
)


def size_trial_sandbox(
    kwargs: dict[str, Any],
    agent_resource_overrides: dict[str, int] | None,
    sandbox_resource_defaults: dict[str, int] | None,
) -> None:
    """Size the sandbox in Harbor's environment ``kwargs`` the way submit checked it, in place.

    Each resource comes from the first of: the run's overrides (agent sandbox only), ``task.toml``, then the
    profile's defaults. The sized config is a copy, because a separate verifier that inherits the task's config
    copies it later and must still see ``task.toml``'s own values.
    """
    if not agent_resource_overrides and not sandbox_resource_defaults:
        return

    role = sandbox_role(kwargs["session_id"], kwargs["trial_paths"].trial_dir.name)
    overrides = (agent_resource_overrides or {}) if role == "agent" else {}
    kwargs["task_env_config"], defaulted = effective_resources(
        kwargs["task_env_config"], overrides=overrides, defaults=sandbox_resource_defaults or {}
    )

    # A task that leans on the profile's defaults may be undersized, so say which values it got.
    if defaulted:
        config = kwargs["task_env_config"]
        logger.warning(
            "The %s sandbox of %s relies on default resources: %s. Set them in task.toml or the run's "
            "execution.sandbox.",
            role,
            kwargs["session_id"],
            ", ".join(f"{field}={getattr(config, field)}" for field in defaulted),
        )


def limit_cpu_threads(persistent_env: dict[str, str], cpus: float | int | None) -> None:
    """Have programs start one thread per CPU the sandbox may use, unless the task sets its own count.

    A container's CPU time is capped, but programs still see every CPU of the machine under it. PyTorch, NumPy's
    BLAS and ``nproc`` then start a thread per machine CPU and get throttled to a crawl. ``OMP_NUM_THREADS`` is the
    one setting all of them read.
    """
    if cpus is not None:
        persistent_env.setdefault("OMP_NUM_THREADS", str(cpus))
