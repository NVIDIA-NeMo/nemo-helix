# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Install or verify one API authentication Secret. Executed by the chart's hook Job."""

import base64
import secrets
import sys

from kubernetes import client, config
from kubernetes.client.exceptions import ApiException

KEY_NAME = "session-encryption-key"


def ensure_key(api: client.CoreV1Api, namespace: str, name: str, install: bool) -> None:
    try:
        secret = api.read_namespaced_secret(name, namespace)
    except ApiException as exc:
        if exc.status != 404:
            raise
        if not install:
            raise ValueError("Secret missing on upgrade; restore it from backup.") from None
        text = base64.b64encode(secrets.token_bytes(32))  # text value injected into the API env
        data = {KEY_NAME: base64.b64encode(text).decode("ascii")}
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

    text = base64.b64decode((secret.data or {})[KEY_NAME], validate=True)
    if len(base64.b64decode(text, validate=True)) != 32:
        raise ValueError("Expected a 256-bit session encryption key.")


if __name__ == "__main__":
    config.load_incluster_config()
    try:
        ensure_key(client.CoreV1Api(), sys.argv[1], sys.argv[2], sys.argv[3] == "install")
    except ApiException as error:
        # API error bodies can contain submitted Secret data. Never print the body.
        sys.exit(f"Auth Secret request failed (HTTP {error.status}).")
    except (KeyError, TypeError, ValueError):
        sys.exit("Auth Secret missing or invalid. Restore it from backup; the hook will not replace it.")
