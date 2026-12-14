# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Install or verify the API signing Secret. Executed by the chart's hook Job."""

import base64
import sys

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from kubernetes import client, config
from kubernetes.client.exceptions import ApiException

KEY = "private-key.pem"


def ensure_key(api: client.CoreV1Api, namespace: str, name: str, install: bool) -> None:
    try:
        secret = api.read_namespaced_secret(name, namespace)
    except ApiException as exc:
        if exc.status != 404:
            raise
        if not install:
            raise ValueError("Signing Secret missing on upgrade; restore it from backup.") from None
        pem = rsa.generate_private_key(public_exponent=65537, key_size=3072).private_bytes(
            serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
        )
        try:
            api.create_namespaced_secret(
                namespace,
                {"metadata": {"name": name}, "immutable": True, "data": {KEY: base64.b64encode(pem).decode("ascii")}},
            )
            return
        except ApiException as conflict:
            if conflict.status != 409:
                raise
        # A concurrent creator won. Verify its key rather than overwriting it.
        secret = api.read_namespaced_secret(name, namespace)

    key = serialization.load_pem_private_key(base64.b64decode((secret.data or {})[KEY], validate=True), password=None)
    if not isinstance(key, rsa.RSAPrivateKey) or key.key_size < 2048:
        raise ValueError("Expected an RSA signing key of at least 2048 bits.")


if __name__ == "__main__":
    config.load_incluster_config()
    try:
        ensure_key(client.CoreV1Api(), sys.argv[1], sys.argv[2], sys.argv[3] == "install")
    except ApiException as error:
        # API error bodies can contain submitted Secret data. Never print the body.
        sys.exit(f"Signing Secret request failed (HTTP {error.status}).")
    except (KeyError, TypeError, ValueError):
        sys.exit("Signing Secret missing or invalid. Restore it from backup; the hook will not replace it.")
