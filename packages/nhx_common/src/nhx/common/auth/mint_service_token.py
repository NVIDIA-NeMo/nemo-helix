# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Mint a direct service workload access token for a client that runs outside NeMo Helix.

Run it where the platform config and token-signing key are mounted, such as the API pod:

    python -m nhx.common.auth.mint_service_token --service-name openshell-credential-driver --ttl 30d

The token is the only output on stdout. It authenticates as ``service:<name>`` with no
delegated principal until it expires. Helix cannot revoke a single token; rotating the
token-signing key revokes every token it signed. Lifetimes are therefore capped at 30 days,
and names that Helix services authenticate as are refused.
"""

from __future__ import annotations

import argparse
import asyncio
import os
import re
import sys
from collections.abc import Sequence
from pathlib import Path

from nhx.common.auth.principal_identifier import InvalidPrincipalIdentifier, parse_service_name
from nhx.common.auth.service_principals import helix_service_names
from nhx.common.auth.workload_tokens import issue_service_workload_access_token_async, validate_workload_access_token
from nhx.common.config import NHX_CONFIG_FILE_PATH_ENV_VAR, AuthConfig, Configuration, HelixConfig

_TTL_UNITS = {"s": 1, "m": 60, "h": 3600, "d": 86400}
_TTL_RE = re.compile(r"^([1-9][0-9]*)([smhd]?)$")
MAX_TTL_SECONDS = 30 * 86400


def parse_ttl(value: str) -> int:
    """Parse a positive lifetime of at most 30 days, such as ``3600``, ``90m``, ``12h`` or ``30d``, into seconds."""
    match = _TTL_RE.match(value.strip())
    if match is None:
        raise argparse.ArgumentTypeError("must be a positive integer with an optional s, m, h or d suffix")
    seconds = int(match.group(1)) * _TTL_UNITS[match.group(2) or "s"]
    if seconds > MAX_TTL_SECONDS:
        raise argparse.ArgumentTypeError("must be at most 30d, because a minted token cannot be revoked")
    return seconds


def _service_name(value: str) -> str:
    try:
        name = parse_service_name(value, label="--service-name")
    except InvalidPrincipalIdentifier as exc:
        raise argparse.ArgumentTypeError(f"{exc}; pass the bare name without the service: prefix") from None
    try:
        helix_names = helix_service_names(strict=True)
    except Exception:
        raise argparse.ArgumentTypeError(
            "cannot load the NeMo Helix service registry to check that the name is not a Helix service identity"
        ) from None
    if name in helix_names:
        raise argparse.ArgumentTypeError(
            f"service:{name} is a NeMo Helix service identity; mint tokens only for components outside Helix"
        )
    return name


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m nhx.common.auth.mint_service_token",
        description="Sign a service:<name> workload access token with the platform token-signing key.",
    )
    parser.add_argument(
        "--config",
        type=Path,
        default=os.environ.get(NHX_CONFIG_FILE_PATH_ENV_VAR) or None,
        help=f"Platform config file. Defaults to ${NHX_CONFIG_FILE_PATH_ENV_VAR}.",
    )
    parser.add_argument("--service-name", type=_service_name, required=True, help="Service name, without service:.")
    parser.add_argument(
        "--ttl",
        type=parse_ttl,
        required=True,
        help="Token lifetime of at most 30d: seconds, or a number with s, m, h or d.",
    )
    return parser


async def _mint_and_validate(auth: AuthConfig, service_name: str, ttl_seconds: int) -> str | None:
    """Return a token only when it validates as the direct service principal under this config."""
    token = await issue_service_workload_access_token_async(auth, service_name=service_name, ttl_seconds=ttl_seconds)
    claims = await validate_workload_access_token(auth, token)
    if claims is None or claims.subject != f"service:{service_name}" or claims.actor is not None:
        return None
    return token


def main(argv: Sequence[str] | None = None) -> int:
    parser = _parser()
    args = parser.parse_args(argv)
    if args.config is None or not args.config.is_file():
        parser.error(f"--config or ${NHX_CONFIG_FILE_PATH_ENV_VAR} must name an existing platform config file")

    auth = Configuration.get_service_config_from_file(str(args.config), AuthConfig)
    if not auth.enabled or auth.oidc.workload is None:
        print(
            "error: refusing to mint: the platform config must set auth.enabled and auth.oidc.workload",
            file=sys.stderr,
        )
        return 2

    # The default token issuer derives from the platform base URL, so read it from the same file.
    Configuration.set_override(Configuration.get_service_config_from_file(str(args.config), HelixConfig))
    try:
        token = asyncio.run(_mint_and_validate(auth, args.service_name, args.ttl))
    except (OSError, RuntimeError, ValueError) as exc:
        # Raised while loading the signing key, before any token exists.
        print(f"error: cannot sign the token: {exc}", file=sys.stderr)
        return 1
    finally:
        Configuration.clear_override(HelixConfig)

    if token is None:
        print("error: the minted token does not validate under this platform config", file=sys.stderr)
        return 1
    sys.stdout.write(f"{token}\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
