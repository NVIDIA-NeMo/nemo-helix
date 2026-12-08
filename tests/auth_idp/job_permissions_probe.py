# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Exercise workspace permissions with the credential issued to a managed Job."""

import os
import sys
from hashlib import sha256
from pathlib import Path

from nemo_helix_plugin.auth.client import AuthenticationClient
from nemo_helix_plugin.client.client import NemoClient
from nemo_helix_plugin.client.errors import PermissionDeniedError
from nemo_helix_plugin.client.types import PreparedRequest
from nemo_helix_plugin.jobs.constants import NEMO_JOB_FILESET_ENVVAR


def run(workspace: str, creator: str, secret_digest: str, can_upload_logs: bool) -> None:
    assert "NHX_PRINCIPAL" not in os.environ
    assert Path(os.environ["NHX_WORKLOAD_IDENTITY_TOKEN_FILE"]).is_file()
    assert sha256(os.environ["NHX_E2E_PROBE_SECRET"].encode()).hexdigest() == secret_digest, (
        "Unexpected injected Secret value"
    )

    with NemoClient.from_config() as client:
        identity = AuthenticationClient.from_client(client).authenticate_bearer_token_get().data()
        assert identity.token_kind == "workload_access_token"
        assert identity.principal != creator
        assert identity.on_behalf_of == creator

        try:
            client.send(
                PreparedRequest(
                    "/apis/entities/v2/workspaces/{workspace}/entities/task_revision",
                    {"workspace": workspace},
                    "GET",
                    None,
                    None,
                    None,
                )
            )
        except PermissionDeniedError:
            pass
        else:
            raise AssertionError("The workload could read internal task revisions")

        log_request = PreparedRequest(
            "/apis/files/v2/workspaces/{workspace}/filesets/{name}/otlp/v1/logs",
            {"workspace": workspace, "name": os.environ[NEMO_JOB_FILESET_ENVVAR]},
            "POST",
            b'{"resourceLogs":[]}',
            "application/json",
            None,
        )
        if can_upload_logs:
            client.send(log_request)
        else:
            try:
                client.send(log_request)
            except PermissionDeniedError:
                pass
            else:
                raise AssertionError("Log upload succeeded without the JobRunner actor grant")

    print("Verified managed job permissions")


if __name__ == "__main__":
    run(sys.argv[1], sys.argv[2], sys.argv[3], sys.argv[4] == "true")
