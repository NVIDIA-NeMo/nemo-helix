# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import os
from dataclasses import replace
from typing import Callable

import httpx
from httpx import post as http_post
from nemo_helix_ext.client.tls import HttpxTLSConfig, httpx_tls_config_from_env
from nemo_helix_plugin.auth.workload_identity import docker_job_workload_group
from nemo_helix_plugin.client.client import NemoClient

from tests.auth_idp.common import jwt_claims
from tests.auth_idp.oidc_test_driver import create_oidc_test_driver
from tests.auth_idp.runtime_contract import AuthIdpCase, DeploymentWorkloadRuntimeConfig, JsonObject, TokenSet
from tests.auth_idp.token_acquisition import exchange_token_with_retries

AUTHENTIK_COMPOSE_WORKLOAD_IDENTITY_PASSWORD = "svc-nemo-token-secret-e2e"
AUTHENTIK_DEFAULT_PASSWORDS_BY_ENVVAR = {
    "AUTHENTIK_WORKLOAD_IDENTITY_PASSWORD": AUTHENTIK_COMPOSE_WORKLOAD_IDENTITY_PASSWORD,
}
TOKEN_EXCHANGE_GRANT_TYPE = "urn:ietf:params:oauth:grant-type:token-exchange"
JWT_TOKEN_TYPE = "urn:ietf:params:oauth:token-type:jwt"
ACCESS_TOKEN_TYPE = "urn:ietf:params:oauth:token-type:access_token"
TOKEN_EXCHANGE_TIMEOUT_SECONDS = 30.0


def _grant_with_password(grant: dict[str, str]) -> dict[str, str]:
    resolved = dict(grant)
    password_env_var = resolved.pop("password_env_var", None)
    if password_env_var and "password" not in resolved:
        password = os.environ.get(password_env_var) or AUTHENTIK_DEFAULT_PASSWORDS_BY_ENVVAR.get(password_env_var)
        if password is None:
            raise AssertionError(f"{password_env_var} must be set for token acquisition")
        resolved["password"] = password
    return resolved


class ComposeAuthIdpRuntime:
    def __init__(self, case: AuthIdpCase, gateway_base_url: str, cleanup: Callable[[], None] | None = None):
        self.case = case
        self._cleanup = cleanup
        self._cleaned_up = False
        self.provider = replace(
            case.provider,
            gateway_base_url=gateway_base_url,
            discovery_url=f"{gateway_base_url}/application/o/nemo/.well-known/openid-configuration",
            token_endpoint=f"{gateway_base_url}/application/o/token/",
        )
        self.gateway_base_url = self.provider.gateway_base_url
        self.discovery_url = self.provider.discovery_url
        self.token_endpoint = self.provider.token_endpoint
        self.workload_token_endpoint = f"{gateway_base_url}/apis/auth/token"
        self._oidc_test_driver = create_oidc_test_driver(
            gateway_base_url=self.gateway_base_url,
            provider_name=self.provider.name,
        )

    def e2e_setup_token(self) -> TokenSet:
        assert self.provider.e2e_setup_password_grant is not None
        assert self.token_endpoint is not None
        token = self._exchange_token(self.token_endpoint, _grant_with_password(self.provider.e2e_setup_password_grant))
        return TokenSet(access_token=token, claims=jwt_claims(token))

    def interactive_user_token(self) -> TokenSet:
        assert self.provider.interactive_user_password_grant is not None
        assert self.token_endpoint is not None
        token = self._exchange_token(self.token_endpoint, self.provider.interactive_user_password_grant)
        return TokenSet(access_token=token, claims=jwt_claims(token))

    def workload_provider_token(self) -> TokenSet:
        assert self.provider.workload_provider_password_grant is not None
        assert self.token_endpoint is not None
        token = self._exchange_token(
            self.token_endpoint,
            _grant_with_password(self.provider.workload_provider_password_grant),
        )
        return TokenSet(access_token=token, claims=jwt_claims(token))

    def workload_subject_token(self) -> str:
        return self.workload_provider_token().access_token

    def unmanaged_kubernetes_subject_token(self) -> str:
        raise AssertionError("compose runtime does not mint Kubernetes subject tokens")

    def exchange_workload_token(self, subject_token: str) -> TokenSet:
        assert self.workload_token_endpoint is not None
        assert self.provider.workload_provider_password_grant is not None
        workload_grant = self.provider.workload_provider_password_grant
        response = http_post(
            self.workload_token_endpoint,
            data={
                "grant_type": TOKEN_EXCHANGE_GRANT_TYPE,
                "client_id": workload_grant["client_id"],
                "subject_token": subject_token,
                "subject_token_type": JWT_TOKEN_TYPE,
                "requested_token_type": ACCESS_TOKEN_TYPE,
                "audience": self.provider.workload_audience,
                "scope": workload_grant.get("scope", "openid email groups"),
            },
            timeout=TOKEN_EXCHANGE_TIMEOUT_SECONDS,
            **httpx_tls_config_from_env(),
        )
        response.raise_for_status()
        token_response = response.json()
        access_token = token_response["access_token"]
        assert token_response.get("token_type", "").lower() == "bearer"
        return TokenSet(access_token=access_token, claims=jwt_claims(access_token))

    def workload_platform_token(self) -> TokenSet:
        return self.workload_provider_token()

    def deployment_workload_runtime_config(self) -> DeploymentWorkloadRuntimeConfig:
        return DeploymentWorkloadRuntimeConfig(
            env=(
                {"name": "NHX_BASE_URL", "value": "https://nemo-gateway:8080"},
                {"name": "NHX_CLIENT_SSL_CERT_FILE", "value": "/etc/nhx/gateway-tls/tls.crt"},
                {"name": "SSL_CERT_FILE", "value": "/etc/nhx/gateway-tls/tls.crt"},
                {"name": "REQUESTS_CA_BUNDLE", "value": "/etc/nhx/gateway-tls/tls.crt"},
            ),
        )

    def e2e_setup_client(self) -> NemoClient:
        return NemoClient(base_url=self.gateway_base_url, auth=self.e2e_setup_token().access_token)

    def interactive_user_client(self) -> NemoClient:
        return NemoClient(base_url=self.gateway_base_url, auth=self.interactive_user_token().access_token)

    def workload_provider_client(self) -> NemoClient:
        return NemoClient(base_url=self.gateway_base_url, auth=self.workload_platform_token().access_token)

    def workload_role_principals(self) -> list[str]:
        return list(self.provider.workload_expected_groups)

    def managed_job_actor_principals(self, workspace: str) -> list[str]:
        return [docker_job_workload_group(workspace)]

    def authenticate_device_flow(
        self,
        *,
        device_authorization_endpoint: str,
        token_endpoint: str,
        client_id: str,
        scope: str,
        username: str,
        password: str,
        tls_config: HttpxTLSConfig,
    ) -> JsonObject:
        with httpx.Client(follow_redirects=False, **tls_config) as client:
            return self._oidc_test_driver.authenticate_device_flow(
                client,
                device_authorization_endpoint=device_authorization_endpoint,
                token_endpoint=token_endpoint,
                client_id=client_id,
                scope=scope,
                username=username,
                password=password,
            )

    def complete_confidential_authorization(
        self,
        *,
        authorization_url: str,
        username: str,
        password: str,
        tls_config: HttpxTLSConfig,
    ) -> str:
        with httpx.Client(follow_redirects=False, **tls_config) as client:
            return self._oidc_test_driver.complete_authorization(
                client,
                authorization_url=authorization_url,
                username=username,
                password=password,
            )

    def cleanup(self) -> None:
        if self._cleaned_up:
            return
        self._cleaned_up = True
        if self._cleanup is not None:
            self._cleanup()

    def _exchange_token(self, token_endpoint: str, grant: dict[str, str]) -> str:
        return exchange_token_with_retries(token_endpoint, grant)
