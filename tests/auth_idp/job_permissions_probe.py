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
from nemo_helix_plugin.entities.client import EntitiesClient

SUCCESS_MESSAGE = "Verified managed job permissions"


def run(workspace: str, creator: str, secret_digest: str) -> None:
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
            EntitiesClient.from_client(client).list_entities(workspace=workspace, entity_type="task_revision").page()
        except PermissionDeniedError:
            pass
        else:
            raise AssertionError("The workload could read internal task revisions")

    print(SUCCESS_MESSAGE)


if __name__ == "__main__":
    run(sys.argv[1], sys.argv[2], sys.argv[3])
