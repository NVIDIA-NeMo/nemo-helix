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

logger = logging.getLogger(__name__)

# Under /tmp because a non-root image's commands can't write /etc, even when asked to run as root.
TLS_DIR = "/tmp/nemo-helix-tls"
GATEWAY_CA = f"{TLS_DIR}/gateway-ca.pem"
CA_BUNDLE = f"{TLS_DIR}/ca-bundle.pem"
REQUESTS_CA_BUNDLE = f"{TLS_DIR}/requests-ca-bundle.pem"
CURL_CA_BUNDLE = f"{TLS_DIR}/curl-ca-bundle.pem"
NODE_EXTRA_CA_CERTS = f"{TLS_DIR}/node-extra-ca-certs.pem"
# Each variable keeps what it named already, a file or a directory of certificates, and adds the gateway CA. Requests
# falls back to CURL_CA_BUNDLE, as it does without REQUESTS_CA_BUNDLE. With no SSL_CERT_FILE the base is the first
# system bundle: Debian/Ubuntu/Alpine, RHEL/Fedora, SUSE, the OpenSSL default some minimal images keep, and last
# Python's certifi, the bundle Python uses when SSL_CERT_FILE is unset.
TRUST_GATEWAY_CA_SCRIPT = """\
set -e
first() { for candidate in "$@"; do if [ -s "$candidate" ]; then printf %s "$candidate"; return; fi; done; }
with_gateway_ca() {
  {
    if [ -d "$1" ]; then for cert in "$1"/*; do if [ -f "$cert" ]; then cat "$cert"; echo; fi; done
    elif [ -n "$1" ]; then cat "$1"; echo; fi
    cat "$GATEWAY_CA"
  } > "$2"
}
certifi=$(python3 -c 'import certifi; print(certifi.where())' 2>/dev/null || true)
system=$(first "${SSL_CERT_FILE:-}" /etc/ssl/certs/ca-certificates.crt /etc/pki/tls/certs/ca-bundle.crt \
/etc/ssl/ca-bundle.pem /etc/ssl/cert.pem "$certifi")
with_gateway_ca "$system" "$CA_BUNDLE"
with_gateway_ca "$(first "${REQUESTS_CA_BUNDLE:-}" "${CURL_CA_BUNDLE:-}" "$system")" "$REQUESTS_CA_BUNDLE_OUT"
with_gateway_ca "$(first "${CURL_CA_BUNDLE:-}" "$system")" "$CURL_CA_BUNDLE_OUT"
with_gateway_ca "$(first "${NODE_EXTRA_CA_CERTS:-}")" "$NODE_EXTRA_CA_CERTS_OUT"
chmod 755 "${CA_BUNDLE%/*}"
chmod 644 "$GATEWAY_CA" "$CA_BUNDLE" "$REQUESTS_CA_BUNDLE_OUT" "$CURL_CA_BUNDLE_OUT" "$NODE_EXTRA_CA_CERTS_OUT"
printf %s "$system"
"""
#: The script's environment: where it finds the gateway CA and where it writes each bundle.
TRUST_GATEWAY_CA_ENV = {
    "GATEWAY_CA": GATEWAY_CA,
    "CA_BUNDLE": CA_BUNDLE,
    "REQUESTS_CA_BUNDLE_OUT": REQUESTS_CA_BUNDLE,
    "CURL_CA_BUNDLE_OUT": CURL_CA_BUNDLE,
    "NODE_EXTRA_CA_CERTS_OUT": NODE_EXTRA_CA_CERTS,
}
#: The environment every later command gets once the gateway CA is trusted, so each TLS library finds its bundle.
TRUSTED_CA_ENV = {
    "SSL_CERT_FILE": CA_BUNDLE,
    "REQUESTS_CA_BUNDLE": REQUESTS_CA_BUNDLE,
    "CURL_CA_BUNDLE": CURL_CA_BUNDLE,
    "NODE_EXTRA_CA_CERTS": NODE_EXTRA_CA_CERTS,
}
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
