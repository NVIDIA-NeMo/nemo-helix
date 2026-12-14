# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Wire names for interactive callbacks. No platform credential is put in the workload."""

import re

INVOCATION_KIND = "community-plugin-invocation"
CAPABILITY_PREFIX = "nhx-invocation."
CALLBACK_PREFIX = "/apis/plugins/-/callbacks"
CAPABILITY_HEADER = "X-NHX-Plugin-Callback"
INTAKE_CALLBACK_PERMISSIONS = {
    "list": "intake.spans.list",
    "groups": "intake.spans.read",
    "ingest": "intake.ingest.create",
}
SUPPORTED_CALLBACK_PERMISSIONS = frozenset({"workspaces.read", *INTAKE_CALLBACK_PERMISSIONS.values()})
# Only these exact HTTP operations authenticate inside the gateway rather than
# via the platform bearer middleware. Never exempt a wildcard reverse proxy.
_CALLBACK_PATH = re.compile(
    r"/apis/plugins/-/callbacks/[a-z][a-z0-9-]{1,79}/apis/intake/v2/workspaces/[a-z][a-z0-9@.+_-]{1,62}/(spans/groups|spans|ingest/spans)"
)


def is_invocation_callback(method: str, path: str) -> bool:
    match = _CALLBACK_PATH.fullmatch(path)
    return match is not None and method == ("POST" if match[1] == "ingest/spans" else "GET")
