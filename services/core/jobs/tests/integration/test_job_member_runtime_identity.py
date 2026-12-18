# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Member provenance cannot supply authority to signed subprocess credentials.

Real Jobs/Files/Secrets/Entity Store and embedded PDP run over ASGI. No executor
is started; the subprocess token issuer and resolver are the production functions.
"""

from functools import partial
from pathlib import Path
from unittest.mock import patch

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from nemo_helix_plugin.secrets.client import SecretsClient
from nemo_helix_plugin.secrets.grants import ReadableSecretsGrant
from nemo_helix_plugin.secrets.types import HelixSecretCreateRequest
from nemo_helix_plugin.workspaces.client import WorkspacesClient
from nemo_helix_plugin.workspaces.types import CreateWorkspaceMemberRequest
from nhx.common.auth import AuthContext, Principal
from nhx.common.auth.workload_tokens import (
    issue_service_workload_access_token,
    issue_subprocess_job_access_token,
    resolve_workload_access_token,
)
from nhx.common.config import get_auth_config
from nhx.common.config.base import OIDCConfig, OIDCWorkloadConfig, TokenSigningConfig
from nhx.common.service.dependencies import get_entity_client
from nhx.core.auth.app.embedded_pdp.data import apply_embedded_policy_document
from nhx.core.files.service import FilesService
from nhx.core.jobs.service import JobsService
from nhx.core.secrets.service import SecretsService
from nhx.testing import TEST_ADMIN_EMAIL, ClientContext, create_test_client
from pydantic import SecretStr


@pytest.mark.parametrize("service_origin", [False, True], ids=["user", "original-service"])
def test_member_credentials_use_authenticated_identity_not_saved_metadata(service_origin: bool, tmp_path: Path):
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    key_file = tmp_path / "workload.pem"
    key_file.write_bytes(
        key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption())
    )
    service = JobsService()
    alice = Principal(
        id="alice",
        account_id="account-alice",
        email="alice@example.com",
        authz_aliases=["alice-alias"],
    )
    victim_bindings = {
        "victim-account": "account-victim",
        "victim-alias": "victim-alias",
        "victim-email": "victim@example.com",
    }
    template = {
        "steps": [
            {
                "name": "run",
                "executor": {
                    "provider": "cpu",
                    "profile": "default",
                    "container": {"image": "busybox:latest", "command": ["true"]},
                },
            }
        ]
    }
    with create_test_client(
        lambda: service,
        FilesService,
        SecretsService,
        auth_enabled=True,
        workspaces=["own", *victim_bindings],
        projects=[],
        client_type=ClientContext,
        auth_bundle_cache_seconds=3600,
        auth_policy_data_refresh_interval=3600,
        dependency_overrides={get_entity_client: service.dependency_provider.get_entity_client},
    ) as ctx:
        portal = ctx.test_client.portal
        assert portal is not None
        admin = ctx.client.with_headers(Principal(id=TEST_ADMIN_EMAIL, email=TEST_ADMIN_EMAIL).get_headers())
        workspaces = WorkspacesClient.from_client(admin)
        workspaces.delete_workspace_member(
            workspace="system", principal_id="*", query_params={"wait_role_propagation": False}
        )
        # Explicitly limit the calling service to own, rather than relying on its
        # default ServiceSystem wildcard. Victim grants test each metadata channel.
        for workspace, principal, roles in [
            ("own", "service:jobs", ["JobsController", "Editor", "ServiceEntityStore"]),
            ("own", alice.id, ["Editor"]),
            ("own", alice.account_id, ["Viewer"]),
            *((name, principal, ["Viewer"]) for name, principal in victim_bindings.items()),
        ]:
            assert principal is not None
            workspaces.create_workspace_member(
                workspace=workspace,
                body=CreateWorkspaceMemberRequest(principal=principal, roles=roles),
                query_params={"wait_role_propagation": False},
            )
        portal.call(apply_embedded_policy_document)
        secret_ids = {
            f"{workspace}/credential": SecretsClient.from_client(admin)
            .create_secret(
                workspace=workspace,
                body=HelixSecretCreateRequest(name="credential", value=SecretStr(f"secret-{workspace}")),
            )
            .data()
            .id
            for workspace in ("own", *victim_bindings)
        }

        config = get_auth_config()
        with (
            patch.object(
                config, "token_signing", TokenSigningConfig(key_id="member-test", private_key_file=str(key_file))
            ),
            patch.object(
                config,
                "oidc",
                OIDCConfig(
                    enabled=True,
                    issuer="https://idp.invalid/",
                    audience="member-test",
                    workload=OIDCWorkloadConfig(client_id="member-test", scope="platform:read platform:write"),
                ),
            ),
        ):
            headers = {
                "Authorization": "Bearer "
                + issue_service_workload_access_token(config, service_name="jobs", on_behalf_of=alice)
            }
            client = ctx.test_client
            # Neither the authenticated delegation nor Alice's unmodified workload
            # credential has access to any victim workspace before member creation.
            # Grant every credential, as a step declaring them all would, so only identity can deny a read.
            readable = ReadableSecretsGrant(readable=secret_ids).service_attributes()
            alice_token = issue_subprocess_job_access_token(
                config, task_id="task-alice", submitter=alice, service_attributes=readable
            )
            for name in victim_bindings:
                path = f"/apis/secrets/v2/workspaces/{name}/secrets/credential/access"
                assert client.get(path, headers=headers).status_code == 403
                assert client.get(path, headers={"Authorization": f"Bearer {alice_token}"}).status_code == 403
            groups = "/apis/jobs/v2/workspaces/own/job-groups"
            group = client.post(
                groups,
                headers=headers,
                json={"source": "test", "name": "credential-provenance", "template": template, "members": [{}]},
            )
            assert group.status_code == 201, group.text
            submitter = {
                "principal_id": "service:evals" if service_origin else "alice",
                "principal_account_id": "account-victim",
                "principal_email": "victim@example.com",
                "principal_authz_aliases": ["victim-alias"],
            }
            if service_origin:
                submitter.update(
                    principal_on_behalf_of="alice",
                    principal_on_behalf_of_account_id="account-victim",
                    principal_on_behalf_of_email="victim@example.com",
                    principal_on_behalf_of_authz_aliases=["victim-alias"],
                )
            member = client.put(
                f"{groups}/{group.json()['id']}/members/0/job",
                headers=headers,
                json={"job": {"source": "test", "spec": {}, "platform_spec": template}, "submitter": submitter},
            )
            assert member.status_code == 200, member.text
            job_id = member.json()["id"]
            job_path = f"/apis/jobs/v2/workspaces/own/jobs/{job_id}"
            prepared = client.put(f"{job_path}/attempts/reserved", headers=headers)
            assert prepared.status_code == 200, prepared.text
            published = client.post(f"{job_path}/attempts/{prepared.json()['id']}/publish", headers=headers)
            assert published.status_code == 200, published.text
            # Protected context is read only as an authorized service, just as the
            # scheduler does. Publication must not reintroduce submitted metadata.
            service_headers = {
                "Authorization": "Bearer " + issue_service_workload_access_token(config, service_name="jobs")
            }
            stored = client.get(f"/apis/entities/v2/entities/{job_id}", headers=service_headers)
            assert stored.status_code == 200, stored.text
            context = AuthContext.model_validate(stored.json()["data"]["_auth_context"])
            token = issue_subprocess_job_access_token(
                config, task_id="task-member", submitter=context.to_principal(), service_attributes=readable
            )
            resolved = portal.call(partial(resolve_workload_access_token, config, token))
            assert resolved is not None
            runtime_headers = {"Authorization": f"Bearer {token}"}
            denied = {
                name: client.get(
                    f"/apis/secrets/v2/workspaces/{name}/secrets/credential/access", headers=runtime_headers
                ).status_code
                for name in victim_bindings
            }
            assert denied == dict.fromkeys(victim_bindings, 403)
            allowed = client.get("/apis/secrets/v2/workspaces/own/secrets/credential/access", headers=runtime_headers)
            assert allowed.status_code == 200, allowed.text
            assert allowed.json()["value"] == "secret-own"
            principal = resolved.principal
            assert principal.verified_workload_delegation
            assert principal.effective_id == alice.id
            assert principal.effective_account_id == alice.account_id
            assert principal.effective_email == alice.email
            assert "alice-alias" in principal.effective_authz_aliases
            assert "victim-alias" not in principal.effective_authz_aliases
            assert context.principal_id == ("service:evals" if service_origin else "alice")
            if service_origin:
                # Actor metadata is also forwarded to legacy trusted-header runtimes.
                # Preserve its accounting ID only, not any supplied privileges.
                assert context.principal_account_id is None
                assert context.principal_email is None
                assert context.principal_authz_aliases == []
            assert context.principal_groups == []
            assert not context.principal_on_behalf_of_groups
            assert context.service_attributes == {}
            # Retry must retain the authenticated context, not replay the original
            # envelope or replace it with the controller's service identity.
            cancelled = client.post(f"{job_path}/cancel", headers=headers)
            assert cancelled.status_code == 200, cancelled.text
            retry = client.put(f"{job_path}/attempts/retry", headers=headers)
            assert retry.status_code == 200, retry.text
            published_retry = client.post(f"{job_path}/attempts/{retry.json()['id']}/publish", headers=headers)
            assert published_retry.status_code == 200, published_retry.text
            after_retry = client.get(f"/apis/entities/v2/entities/{job_id}", headers=service_headers)
            assert after_retry.status_code == 200, after_retry.text
            assert AuthContext.model_validate(after_retry.json()["data"]["_auth_context"]) == context
