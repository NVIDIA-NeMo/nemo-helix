# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Exercise managed deployment auth as a client with no Helix auth support."""

import json
import sys
import time
from hashlib import sha256
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen


def run(
    proxy_url: str,
    allowed_workspace: str,
    denied_workspace: str,
    creator: str,
    secret_name: str,
    secret_digest: str,
) -> None:
    deadline = time.monotonic() + 90
    while True:
        try:
            with urlopen(f"{proxy_url}/healthz", timeout=5) as response:
                assert response.status == 200
            break
        except (URLError, TimeoutError):
            if time.monotonic() >= deadline:
                raise
            time.sleep(1)

    # Use ordinary HTTP, without a token provider, subject-token reads, or SDK.
    with urlopen(f"{proxy_url}/apis/auth/authenticate", timeout=30) as response:
        identity = json.load(response)
    assert identity["token_kind"] == "workload_access_token", identity
    assert identity["principal"] != creator, identity
    assert identity["on_behalf_of"] == creator, identity

    with urlopen(f"{proxy_url}/apis/entities/v2/workspaces/{allowed_workspace}", timeout=30) as response:
        workspace = json.load(response)
    assert workspace["name"] == allowed_workspace, workspace

    # Caller-supplied credentials and identity headers must not elevate access.
    request = Request(
        f"{proxy_url}/apis/entities/v2/workspaces/{denied_workspace}",
        headers={
            "Authorization": "Bearer caller-controlled-token",
            "X-NHX-Principal-Id": "service:deployments",
            "X-NHX-Principal-On-Behalf-Of": "service:deployments",
        },
    )
    try:
        with urlopen(request, timeout=30) as response:
            raise AssertionError(f"Unbound workspace access succeeded: {response.status}")
    except HTTPError as exc:
        assert exc.code == 403, f"Expected RBAC denial, received {exc.code}: {exc.read()!r}"
    secret_path = f"secrets/{secret_name}/access"
    with urlopen(f"{proxy_url}/apis/secrets/v2/workspaces/{allowed_workspace}/{secret_path}", timeout=30) as response:
        secret_value = json.load(response)["value"]
    assert sha256(secret_value.encode()).hexdigest() == secret_digest, "Unexpected deployment Secret value"

    try:
        with urlopen(f"{proxy_url}/apis/secrets/v2/workspaces/{denied_workspace}/{secret_path}", timeout=30):
            raise AssertionError("Secret access in the unbound workspace succeeded")
    except HTTPError as exc:
        assert exc.code == 403, f"Expected a Secret permission denial, received {exc.code}"
    print("Managed proxy preserves creator identity and workspace permissions")


if __name__ == "__main__":
    run(*sys.argv[1:])
