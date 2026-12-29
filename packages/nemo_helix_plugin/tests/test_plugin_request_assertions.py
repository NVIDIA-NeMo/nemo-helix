# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import time
from typing import Annotated, Any

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi import Depends, FastAPI
from fastapi.testclient import TestClient
from jwt.algorithms import RSAAlgorithm
from nemo_helix_plugin.deployable_plugins.token_contract import PLUGIN_TOKEN_TYPE
from nemo_helix_plugin.deployable_plugins.verifier import PluginTokenVerifier


@pytest.fixture(scope="module")
def key() -> rsa.RSAPrivateKey:
    return rsa.generate_private_key(public_exponent=65537, key_size=2048)


@pytest.fixture
def client(key: rsa.RSAPrivateKey, monkeypatch: pytest.MonkeyPatch) -> TestClient:
    verifier = PluginTokenVerifier(
        issuer="helix", audience="nhx-plugin:demo", jwks_url="http://localhost/plugin-jwks", key_id="test"
    )
    jwk = jwt.PyJWK.from_dict(RSAAlgorithm.to_jwk(key.public_key(), as_dict=True) | {"kid": "test", "alg": "RS256"})
    monkeypatch.setattr(verifier.keys, "get_signing_key_from_jwt", lambda _: jwk)
    app = FastAPI()

    @app.get("/workspaces/{workspace}/status")
    def status(workspace: str, claims: Annotated[dict, Depends(verifier)]) -> dict:
        return {"workspace": workspace, "sub": claims["sub"]}

    return TestClient(app)


def bearer(key: rsa.RSAPrivateKey, overrides: dict[str, Any], typ: str = PLUGIN_TOKEN_TYPE) -> dict[str, str]:
    now = int(time.time())
    claims = {
        "iss": "helix",
        "aud": "nhx-plugin:demo",
        "sub": "user",
        "workspace": "alpha",
        "access": "read",
        "jti": "request-id",
        "iat": now,
        "exp": now + 60,
    } | overrides
    return {
        "Authorization": "Bearer " + jwt.encode(claims, key, algorithm="RS256", headers={"typ": typ, "kid": "test"})
    }


def test_verified_request(client: TestClient, key: rsa.RSAPrivateKey) -> None:
    response = client.get("/workspaces/alpha/status", headers=bearer(key, {}))
    assert response.status_code == 200 and response.json() == {"workspace": "alpha", "sub": "user"}


@pytest.mark.parametrize(
    "claims,status",
    [
        ({"aud": "nhx-plugin:other"}, 401),
        ({"iss": "other"}, 401),
        ({"exp": 1}, 401),
        ({"iat": 4102444800, "exp": 4102444860}, 401),
        ({"exp": 4102444860}, 401),
        ({"jti": ""}, 401),
        ({"workspace": "other"}, 403),
        ({"access": "write"}, 403),
    ],
)
def test_invalid_claims(client: TestClient, key: rsa.RSAPrivateKey, claims: dict, status: int) -> None:
    assert client.get("/workspaces/alpha/status", headers=bearer(key, claims)).status_code == status


def test_absent_bad_signature_and_wrong_type(client: TestClient, key: rsa.RSAPrivateKey) -> None:
    assert client.get("/workspaces/alpha/status").status_code == 401
    assert client.get("/workspaces/alpha/status", headers=bearer(key, {}, typ="JWT")).status_code == 401
    assert (
        client.get(
            "/workspaces/alpha/status",
            headers=bearer(rsa.generate_private_key(public_exponent=65537, key_size=2048), {}),
        ).status_code
        == 401
    )
