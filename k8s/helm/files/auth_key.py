# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Install or verify one API authentication Secret. Executed by the chart's hook Job."""

import base64
import secrets
import sys

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from kubernetes import client, config
from kubernetes.client.exceptions import ApiException

KEY_NAMES = {"signing": "private-key.pem", "session": "session-encryption-key"}


def new_key(kind: str) -> bytes:
    if kind == "session":
        # The session code reads a text env var. Encode the 256 random bits for transport.
        return base64.b64encode(secrets.token_bytes(32))
    return rsa.generate_private_key(public_exponent=65537, key_size=3072).private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
    )


def ensure_key(api: client.CoreV1Api, namespace: str, name: str, install: bool, kind: str) -> None:
    key_name = KEY_NAMES[kind]
    try:
        secret = api.read_namespaced_secret(name, namespace)
    except ApiException as exc:
        if exc.status != 404:
            raise
        if not install:
            raise ValueError("Secret missing on upgrade; restore it from backup.") from None
        data = {key_name: base64.b64encode(new_key(kind)).decode("ascii")}
        try:
            api.create_namespaced_secret(
                namespace,
                {"metadata": {"name": name}, "immutable": True, "data": data},
            )
            return
        except ApiException as conflict:
            if conflict.status != 409:
                raise
        # A concurrent creator won. Verify its key rather than overwriting it.
        secret = api.read_namespaced_secret(name, namespace)

    raw = base64.b64decode((secret.data or {})[key_name], validate=True)
    if kind == "session":
        if len(base64.b64decode(raw, validate=True)) != 32:
            raise ValueError("Expected a 256-bit session encryption key.")
        return
    key = serialization.load_pem_private_key(raw, password=None)
    if not isinstance(key, rsa.RSAPrivateKey) or key.key_size < 2048:
        raise ValueError("Expected an RSA signing key of at least 2048 bits.")


if __name__ == "__main__":
    config.load_incluster_config()
    try:
        ensure_key(client.CoreV1Api(), sys.argv[1], sys.argv[2], sys.argv[3] == "install", sys.argv[4])
    except ApiException as error:
        # API error bodies can contain submitted Secret data. Never print the body.
        sys.exit(f"Auth Secret request failed (HTTP {error.status}).")
    except (KeyError, TypeError, ValueError):
        sys.exit("Auth Secret missing or invalid. Restore it from backup; the hook will not replace it.")
