# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Signed workload exchange through the merged platform and persisted encrypted Secrets."""

import fcntl
import json
import os
import shutil
import subprocess
import threading
from datetime import datetime, timedelta, timezone
from functools import partial
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi import HTTPException
from nemo_helix_plugin.auth import AuthContext
from nemo_helix_plugin.entities.client import AsyncEntitiesClient
from nemo_helix_plugin.secrets.client import SecretsClient
from nemo_helix_plugin.secrets.grants import ReadableSecretsGrant
from nemo_helix_plugin.secrets.types import HelixSecretCreateRequest, HelixSecretUpdateRequest
from nemo_helix_plugin.workspaces.client import WorkspacesClient
from nemo_helix_plugin.workspaces.types import (
    CreateWorkspaceMemberRequest,
    CreateWorkspaceQueryParams,
    CreateWorkspaceRequest,
    WorkspaceMemberQueryParams,
)
from nhx.common.auth.models import Principal
from nhx.common.auth.workload_delegations import (
    DOCKER_OPAQUE_WORKLOAD_PROOF_TOKEN_TYPE,
    WorkloadDelegationEntity,
    WorkloadDelegationScope,
    create_opaque_docker_proof_token,
    docker_workload_delegation_name,
    kubernetes_pod_uid_delegation_name,
)
from nhx.common.auth.workload_tokens import (
    issue_service_workload_access_token,
    issue_subprocess_job_access_token,
    resolve_workload_access_token,
)
from nhx.common.config import AuthConfig
from nhx.common.config.base import OIDCConfig, OIDCWorkloadConfig
from nhx.common.entities import EntityClient
from nhx.core.auth.api.v2.workload_token_exchange import (
    KUBERNETES_POD_UID_REFERENCE_NAME,
    TOKEN_EXCHANGE_GRANT_TYPE,
    DecodedSubjectToken,
    VerifiedWorkloadReference,
    WorkloadTokenExchangeService,
)
from nhx.core.auth.app.embedded_pdp.data import apply_embedded_policy_document
from nhx.core.auth.app.seeding import run_seeding
from nhx.core.auth.config import AuthServiceConfig
from nhx.core.auth.service import AuthService
from nhx.core.secrets.service import SecretsService
from nhx.testing import (
    TEST_ADMIN_EMAIL,
    ClientContext,
    create_test_client,
    short_unique_name,
)
from pydantic import SecretStr

pytestmark = pytest.mark.integration


@pytest.fixture(scope="session")
def launcher_binary(tmp_path_factory: pytest.TempPathFactory) -> Path:
    go = shutil.which("go")
    if go is None:
        pytest.skip("Go toolchain is required for the launcher/server integration")
    root = Path(__file__).resolve().parents[4]
    # A cold build costs about 30 CPU-seconds. Build once per session, not once per xdist
    # worker: under xdist each worker's base temp sits inside the session's shared one.
    shared = tmp_path_factory.getbasetemp()
    if os.environ.get("PYTEST_XDIST_WORKER"):
        shared = shared.parent
    binary = shared / "jobs-launcher"
    with (shared / "jobs-launcher.lock").open("w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if not binary.exists():
            partial_binary = shared / f"jobs-launcher.{os.getpid()}"
            subprocess.run(
                [go, "build", "-o", str(partial_binary), "."],
                cwd=root / "services/core/jobs/jobs-launcher",
                check=True,
            )
            partial_binary.rename(binary)
    return binary


@pytest.mark.parametrize(
    "proof_kind,kind",
    [
        ("docker", "job"),
        ("docker", "deployment"),
        ("kubernetes", "job"),
        ("kubernetes", "deployment"),
        ("subprocess", "job"),
    ],
)
@pytest.mark.parametrize(
    "outcome",
    [
        "allowed",
        "missing-grant",
        "cross-workspace",
        "cross-workspace-allowed",
        "alias-grant",
        "undeclared",
        "recreated",
        "rotated",
        "scope-denied",
        "tampered",
    ],
)
def test_signed_workload_reads_persisted_secret(
    kind: str,
    proof_kind: str,
    outcome: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    request: pytest.FixtureRequest,
) -> None:
    if proof_kind == "subprocess" and outcome == "scope-denied":
        pytest.skip("The subprocess backend mints its token with the workload scope; nothing requests one")
    # Build (or wait for) the launcher before the platform starts, so the build does not
    # compete with it for CPU. Only the allowed case runs the launcher, and only with an exchange proof.
    runs_launcher = outcome == "allowed" and proof_kind != "subprocess"
    launcher_binary = request.getfixturevalue("launcher_binary") if runs_launcher else None
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    key_file = tmp_path / "workload.pem"
    key_file.write_bytes(
        key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    )
    config = AuthConfig(
        enabled=True,
        policy_decision_point_base_url="http://127.0.0.1",
        policy_decision_point_provider="embedded",
        oidc=OIDCConfig(
            enabled=True,
            issuer="https://idp.invalid/",
            audience="nemo-helix",
            workload=OIDCWorkloadConfig(
                client_id="nemo-helix-workload",
                audience="nemo-helix",
                scope="platform:read platform:write secrets:read jobs:read",
                token_private_key_file=str(key_file),
                token_key_id="local-repro-key",
            ),
        ),
    )
    # There is no external IdP in this in-process integration.
    monkeypatch.setattr(
        "nhx.common.auth.middleware.resolve_workload_subject_token",
        AsyncMock(return_value=None),
    )
    monkeypatch.setattr("nhx.common.auth.jwt.JWTValidator.validate_token", AsyncMock(return_value=None))

    with create_test_client(
        SecretsService,
        AuthService,
        auth_enabled=False,
        workspaces=[],
        projects=[],
        client_type=ClientContext,
        service_configs={
            AuthConfig: config,
            AuthService: AuthServiceConfig(
                enabled=True,
                policy_decision_point_provider="embedded",
                policy_decision_point_base_url="http://127.0.0.1",
                admin_email=TEST_ADMIN_EMAIL,
                allowed_service_principals=["integration-test"],
                # No background refresh during the test. A rebuild holds the event loop for
                # seconds on a loaded CI runner; at a 0.1 s interval the loop rebuilt without
                # pause and starved the launcher's requests past --timeout. Grants are
                # applied with reload_policy() below instead.
                policy_data_refresh_interval=3600,
            ),
        },
    ) as ctx:
        auth_headers = {"Authorization": "Bearer " + issue_service_workload_access_token(config, service_name="auth")}
        auth_entities = EntityClient(AsyncEntitiesClient.from_client(ctx.async_client.with_headers(auth_headers)))
        portal = ctx.test_client.portal
        assert portal is not None

        def reload_policy() -> None:
            portal.call(apply_embedded_policy_document)

        assert portal.call(partial(run_seeding, auth_entities))
        reload_policy()
        # The explicit reloads replace waiting for the refresh loop to pick up role bindings.
        no_wait_workspace = CreateWorkspaceQueryParams(wait_role_propagation=False)
        no_wait_member = WorkspaceMemberQueryParams(wait_role_propagation=False)
        admin = ctx.client.with_headers(auth_headers)
        workspaces = WorkspacesClient.from_client(admin)
        workspace = short_unique_name("workload-secret")
        other = short_unique_name("other-secret")
        secret_values = {workspace: "persisted-value", other: "other-workspace-value"}
        for name in secret_values:
            workspaces.create_workspace(body=CreateWorkspaceRequest(name=name), query_params=no_wait_workspace).data()
        reload_policy()
        secrets = SecretsClient.from_client(admin)
        secret_ids = {
            name: secrets.create_secret(
                workspace=name,
                body=HelixSecretCreateRequest(name="credential", value=SecretStr(value)),
            )
            .data()
            .id
            for name, value in secret_values.items()
        }
        creator = Principal(
            id="creator-id",
            email="creator@example.com",
            groups=["runtime-readers"],
            authz_aliases=["creator-alias"],
        )
        if outcome != "missing-grant":
            workspaces.create_workspace_member(
                workspace=workspace,
                body=CreateWorkspaceMemberRequest(
                    principal="creator-alias" if outcome == "alias-grant" else "runtime-readers", roles=["Viewer"]
                ),
                query_params=no_wait_member,
            ).data()
        if outcome == "cross-workspace-allowed":
            workspaces.create_workspace_member(
                workspace=other,
                body=CreateWorkspaceMemberRequest(principal="runtime-readers", roles=["Viewer"]),
                query_params=no_wait_member,
            ).data()
        reload_policy()
        scope = WorkloadDelegationScope(
            workload_workspace=workspace,
            workload_kind=kind,
            workload_instance_id="runtime-instance",
        )
        name = docker_workload_delegation_name(scope=scope, workload_generation="generation-1")
        bound_reference_name = None
        bound_reference_value = None
        workload_subject = name
        proof, proof_hash = create_opaque_docker_proof_token(name)
        if proof_kind == "kubernetes":
            workload_subject = "system:serviceaccount:nemo-runs:job-runner"
            bound_reference_name = KUBERNETES_POD_UID_REFERENCE_NAME
            bound_reference_value = "pod-uid-123"
            name = kubernetes_pod_uid_delegation_name(
                workload_audience="nemo-helix", workload_subject=workload_subject, pod_uid=bound_reference_value
            )
            proof = "kubernetes-subject-proof"
            proof_hash = None

            async def review_subject(
                self, config: AuthConfig, subject_token: str, audience: str
            ) -> DecodedSubjectToken:
                # Stub Kubernetes token validation and keep delegation and minting real.
                if subject_token != proof or audience != "nemo-helix-workload":
                    raise HTTPException(status_code=401, detail="Invalid workload proof")
                return DecodedSubjectToken(
                    claims={"sub": workload_subject, "groups": ["system:serviceaccounts"]},
                    bound_reference=VerifiedWorkloadReference(
                        name=KUBERNETES_POD_UID_REFERENCE_NAME, value="pod-uid-123"
                    ),
                )

            monkeypatch.setattr(WorkloadTokenExchangeService, "decode_subject_token", review_subject)
        auth_context = AuthContext.from_principal(creator)
        # Auth signs a delegation's service attributes only for a Job's step.
        job_fields = {"job_id": "runtime-job", "attempt_id": "attempt-1", "step_id": "step-1"} if kind == "job" else {}
        if kind == "job":
            # The Jobs controller grants a step's token the Secrets the step declared.
            readable = {f"{other}/credential": secret_ids[other]}
            if outcome != "undeclared":
                readable[f"{workspace}/credential"] = secret_ids[workspace]
            auth_context.service_attributes = {
                "evals": {"build": "b-1"},
                **ReadableSecretsGrant(readable=readable).service_attributes(),
            }
        delegation = WorkloadDelegationEntity(
            name=name,
            workspace="system",
            workload_subject=workload_subject,
            workload_audience="nemo-helix",
            workload_workspace=workspace,
            workload_kind=kind,
            workload_id="runtime-instance",
            workload_generation="generation-1",
            **job_fields,
            auth_context=auth_context,
            opaque_subject_token_hash=proof_hash,
            bound_reference_name=bound_reference_name,
            bound_reference_value=bound_reference_value,
            expires_at=datetime.now(timezone.utc) + timedelta(minutes=10),
        )
        portal.call(partial(auth_entities.create, delegation))
        if proof_kind == "subprocess":
            # The subprocess backend signs its child's token itself, with the same grants, and no exchange.
            token = issue_subprocess_job_access_token(
                config,
                task_id="task-1",
                submitter=creator,
                job_id="runtime-job",
                attempt_id="attempt-1",
                service_attributes=auth_context.service_attributes,
            )
        else:
            token = _exchange(ctx, proof, proof_kind, outcome)
        if outcome == "recreated":
            # A Secret deleted and created again under its name after the token was issued is a different Secret.
            secrets.delete_secret(workspace=workspace, name="credential")
            secrets.create_secret(
                workspace=workspace,
                body=HelixSecretCreateRequest(name="credential", value=SecretStr("replacement-value")),
            ).data()
        if outcome == "rotated":
            secret_values[workspace] = "rotated-value"
            secrets.update_secret(
                workspace=workspace, name="credential", body=HelixSecretUpdateRequest(value=SecretStr("rotated-value"))
            ).data()
        if outcome == "tampered":
            parts = token.split(".")
            parts[2] = ("A" if parts[2][0] != "A" else "B") + parts[2][1:]
            token = ".".join(parts)
        if outcome == "allowed":
            service_token = issue_service_workload_access_token(config, service_name="jobs", on_behalf_of=creator)
            control = ctx.test_client.get(
                f"/apis/secrets/v2/workspaces/{workspace}/secrets/credential/access",
                headers={"Authorization": f"Bearer {service_token}"},
            )
            print(
                "signed service:jobs delegation control",
                control.status_code,
                flush=True,
            )
            assert control.status_code == 200, control.text
            resolved = portal.call(partial(resolve_workload_access_token, config, token))
            assert resolved is not None
            print(
                "verified exchanged identity",
                {
                    "actor": resolved.principal.id,
                    "caller_kind": resolved.principal.caller_kind,
                    "subject_groups": resolved.principal.on_behalf_of_groups,
                },
                flush=True,
            )
            assert resolved.principal.on_behalf_of == "creator-id"
            assert resolved.principal.on_behalf_of_email == "creator@example.com"
            assert resolved.principal.on_behalf_of_groups == ["runtime-readers"]
            assert resolved.principal.on_behalf_of_authz_aliases == [
                "creator-id",
                "creator@example.com",
                "creator-alias",
            ]
        target = other if outcome.startswith("cross-workspace") else workspace
        response = ctx.test_client.get(
            f"/apis/secrets/v2/workspaces/{target}/secrets/credential/access",
            headers={"Authorization": f"Bearer {token}"},
        )
        print(
            "signed workload Secret access",
            outcome,
            response.status_code,
            response.text if response.status_code != 200 else "value retrieved",
            flush=True,
        )
        # Only a token whose grant lists the Secret reads its value: a Deployment's has no grant.
        allowed = kind == "job" and outcome in {"allowed", "cross-workspace-allowed", "alias-grant", "rotated"}
        assert response.status_code == (200 if allowed else 401 if outcome == "tampered" else 403), response.text
        if allowed:
            assert response.json()["value"] == secret_values[target]
        if kind == "job" and outcome == "undeclared":
            # A Job tells a missing Secret from an undeclared one, so an optional Secret can fall back when absent.
            missing = ctx.test_client.get(
                f"/apis/secrets/v2/workspaces/{workspace}/secrets/never-created/access",
                headers={"Authorization": f"Bearer {token}"},
            )
            assert missing.status_code == 404, missing.text
        if allowed and runs_launcher:
            assert launcher_binary is not None
            _run_launcher_against_service(
                ctx, launcher_binary, proof, workspace, secret_ids[workspace], tmp_path, creator
            )


def _exchange(ctx: ClientContext, proof: str, proof_kind: str, outcome: str) -> str:
    """The access token the exchange gives a Docker or Kubernetes workload for *proof*."""
    exchanged = ctx.test_client.post(
        "/apis/auth/token",
        data={
            "grant_type": TOKEN_EXCHANGE_GRANT_TYPE,
            "client_id": "nemo-helix-workload",
            "subject_token": proof,
            "subject_token_type": DOCKER_OPAQUE_WORKLOAD_PROOF_TOKEN_TYPE
            if proof_kind == "docker"
            else "urn:ietf:params:oauth:token-type:jwt",
            "scope": "jobs:read" if outcome == "scope-denied" else "secrets:read",
        },
    )
    print("exchange", outcome, exchanged.status_code, flush=True)
    assert exchanged.status_code == 200, exchanged.text
    return exchanged.json()["access_token"]


def _run_launcher_against_service(
    ctx: ClientContext,
    binary: Path,
    proof: str | None,
    workspace: str,
    secret_id: str | None,
    tmp_path: Path,
    creator: Principal,
) -> None:
    # Bridge real Go HTTP to the in-process services; only discovery's advertised
    # address changes to the temporary listener. Exchange and authorization are real.
    class Bridge(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            self.forward()

        def do_POST(self) -> None:
            self.forward()

        def log_message(self, format: str, *args: object) -> None:
            pass

        def forward(self) -> None:
            response = ctx.test_client.request(
                self.command,
                self.path,
                content=self.rfile.read(int(self.headers.get("Content-Length", "0"))),
                headers={key: value for key, value in self.headers.items() if key.lower() != "host"},
            )
            content = response.content
            if self.path == "/apis/auth/discovery":
                data = response.json()
                data["oidc"]["workload_token_endpoint"] = f"http://127.0.0.1:{server.server_port}/apis/auth/token"
                content = json.dumps(data).encode()
            self.send_response(response.status_code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(content)))
            self.end_headers()
            self.wfile.write(content)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Bridge)
    thread = threading.Thread(target=server.serve_forever)
    thread.start()
    try:
        proof_file = tmp_path / "proof"
        proof_file.write_text(proof or "")
        env = {key: value for key, value in os.environ.items() if not key.startswith(("NHX_", "NEMO_", "OTEL_"))}
        env.update(
            {
                "NHX_BASE_URL": f"http://127.0.0.1:{server.server_port}",
                "NHX_WORKLOAD_IDENTITY_TOKEN_FILE": str(proof_file),
                "NHX_ACCESS_TOKEN_FILE": "/missing/ignored-when-workload-selected",
                # The Jobs controller's reference: the Secret's name and the ID recorded when the Job was authorized.
                "NEMO_JOB_SECRETS": f"TEST_SECRET={workspace}/credential#{secret_id or ''}",
            }
        )
        if proof is None:
            env.pop("NHX_WORKLOAD_IDENTITY_TOKEN_FILE")
            env.pop("NHX_ACCESS_TOKEN_FILE")
            env["NHX_PRINCIPAL"] = creator.model_dump_json(exclude_none=True)
        child_marker = tmp_path / "child-started"
        check_script = tmp_path / "check-secret.sh"
        check_script.write_text(f'touch "{child_marker}" && test "$TEST_SECRET" = "persisted-value"')
        child = [str(binary), "run", "--", "/bin/sh", str(check_script)]
        result = subprocess.run(child, env=env, capture_output=True, text=True, timeout=60)
        assert result.returncode == 0, result.stderr
        assert child_marker.exists()
        assert "persisted-value" not in result.stdout + result.stderr
        # A selected credential failure must stop before child execution.
        proof_file.write_text("invalid-proof")
        if proof is None:
            env.pop("NHX_PRINCIPAL")
        denied_child_marker = tmp_path / "denied-child-started"
        result = subprocess.run(
            [str(binary), "run", "--", "/usr/bin/touch", str(denied_child_marker)],
            env=env,
            capture_output=True,
            text=True,
            timeout=60,
        )
        assert result.returncode != 0
        assert not denied_child_marker.exists()
    finally:
        server.shutdown()
        thread.join()
        server.server_close()


@pytest.mark.parametrize("grant", ["group", "email", "alias", "account", "delegated"])
def test_trusted_launcher_reads_granted_secret(launcher_binary: Path, tmp_path: Path, grant: str) -> None:
    with create_test_client(SecretsService, auth_enabled=True, client_type=ClientContext) as ctx:
        admin = ctx.client.with_headers({"X-NHX-Principal-Id": TEST_ADMIN_EMAIL})
        workspace = short_unique_name("trusted-secret")
        workspaces = WorkspacesClient.from_client(admin)
        creator = Principal(
            id="creator-id",
            email="creator@example.com",
            groups=["runtime-readers"],
            account_id="account-creator",
            authz_aliases=["creator-alias"],
        )
        granted_principal = {
            "group": "runtime-readers",
            "email": "creator@example.com",
            "alias": "creator-alias",
            "account": "account-creator",
            "delegated": "runtime-readers",
        }[grant]
        if grant == "delegated":
            creator = Principal(
                id="service:garak",
                groups=["actor-group"],
                on_behalf_of="creator-id",
                on_behalf_of_email=creator.email,
                on_behalf_of_groups=creator.groups,
                on_behalf_of_account_id=creator.account_id,
                on_behalf_of_authz_aliases=creator.authz_aliases,
            )
        workspaces.create_workspace(body=CreateWorkspaceRequest(name=workspace)).data()
        workspaces.create_workspace_member(
            workspace=workspace,
            body=CreateWorkspaceMemberRequest(principal=granted_principal, roles=["Viewer"]),
            query_params={"wait_role_propagation": True},
        ).data()
        secret_id = (
            SecretsClient.from_client(admin)
            .create_secret(
                workspace=workspace,
                body=HelixSecretCreateRequest(name="credential", value=SecretStr("persisted-value")),
            )
            .data()
            .id
        )
        _run_launcher_against_service(ctx, launcher_binary, None, workspace, secret_id, tmp_path, creator)
