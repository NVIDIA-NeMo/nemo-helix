# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import json
import re
from urllib.parse import urlencode, urljoin, urlparse
from uuid import uuid4

import pytest
from nhx.common.auth.discovery import AuthDiscoveryResponse, ConfidentialOidcAdvertisedClient
from nhx.studio.static_files import RUNTIME_CONFIG_ELEMENT_ID, render_runtime_config
from nhx.testing import grant_workspace_role
from playwright.sync_api import Page, Route, expect

from tests.auth_idp.browser_fixtures import AuthBrowser
from tests.auth_idp.common import require_capability, runtime_tls_config

pytestmark = [
    pytest.mark.auth_idp,
    pytest.mark.auth_idp_runtime,
    pytest.mark.e2e,
    pytest.mark.xdist_group("idp-live"),
]


def _configure_confidential_studio_client(auth_browser: AuthBrowser, gateway_base_url: str, studio_url: str) -> None:
    discovery_response = auth_browser.context.request.get(f"{gateway_base_url}/apis/auth/discovery")
    assert discovery_response.status == 200, discovery_response.text()

    discovery = AuthDiscoveryResponse.model_validate(discovery_response.json())
    assert discovery.oidc is not None
    confidential_client = next(
        (client for client in discovery.oidc.clients if isinstance(client, ConfidentialOidcAdvertisedClient)),
        None,
    )
    assert confidential_client is not None
    settings_override = {
        "VITE_AUTH_MODE": "confidential",
        "VITE_AUTH_CLIENT_ID": confidential_client.client_id,
        "VITE_AUTH_AUTHORITY": confidential_client.issuer,
        "VITE_AUTH_BEARER_TOKEN_SOURCE": "access_token",
    }
    runtime_config = re.compile(
        rf'<script type="application/json" id="{RUNTIME_CONFIG_ELEMENT_ID}">(?P<settings>.*?)</script>',
        re.DOTALL,
    )

    def serve_confidential_studio(route: Route) -> None:
        response = route.fetch()

        def render_config(match: re.Match[str]) -> str:
            settings = json.loads(match["settings"])
            return render_runtime_config({**settings, **settings_override})

        body, replaced = runtime_config.subn(render_config, response.text(), count=1)
        assert replaced == 1, "Studio did not include its runtime configuration"
        route.fulfill(response=response, body=body)

    auth_browser.page.route(f"{studio_url}*", serve_confidential_studio)


def test_confidential_callback_sets_a_browser_session_cookie(
    auth_idp_case, auth_idp_runtime, auth_browser: AuthBrowser
):
    require_capability(auth_idp_case, "confidential_oidc")

    gateway = auth_idp_runtime.gateway_base_url.rstrip("/")
    login_path = "/apis/auth/v2/login"
    session_path = "/apis/auth/v2/session"
    session_url = gateway + session_path
    page = auth_browser.page
    assert auth_browser.context.request.get(session_url).status == 401

    login_query = urlencode({"client": "confidential", "return_to": session_path})
    with page.expect_response(lambda response: urlparse(response.url).path == login_path) as login_response:
        page.goto(f"{gateway}{login_path}?{login_query}")
    response = login_response.value
    assert response.status in {302, 303, 307, 308}
    login_cookies = [
        cookie["name"]
        for cookie in auth_browser.context.cookies(gateway)
        if cookie["name"].startswith("__Host-nhx_oidc_login")
    ]
    assert len(login_cookies) == 1

    callback_url = auth_idp_runtime.complete_confidential_authorization(
        authorization_url=urljoin(response.url, response.headers["location"]),
        username=auth_idp_case.provider.interactive_user_username,
        password=auth_idp_case.provider.interactive_user_password,
        tls_config=runtime_tls_config(auth_idp_runtime),
    )
    session = page.goto(callback_url)
    assert session is not None
    assert session.status == 200
    destination = session.url.partition("?")[0]
    assert destination == session_url
    assert session.json()["email"] == auth_idp_case.provider.interactive_user_expected_email

    cookies = {cookie["name"]: cookie for cookie in auth_browser.context.cookies(gateway)}
    assert login_cookies[0] not in cookies
    session_cookie = cookies["nhx_session"]
    assert session_cookie["httpOnly"] is True
    assert session_cookie["secure"] is True
    assert session_cookie["sameSite"] == "Lax"
    assert session_cookie["path"] == "/"


def test_studio_confidential_browser_session_enforces_browser_security_contract(
    auth_idp_case,
    auth_idp_runtime,
    auth_idp_workspace,
    auth_browser: AuthBrowser,
    cross_origin_url: str,
) -> None:
    require_capability(auth_idp_case, "confidential_oidc")
    require_capability(auth_idp_case, "workspace_rbac")

    gateway_base_url = auth_idp_runtime.gateway_base_url.rstrip("/")
    expected_email = auth_idp_case.provider.interactive_user_expected_email
    studio_path = f"/studio/workspaces/{auth_idp_workspace}"
    studio_url = f"{gateway_base_url}{studio_path}"
    login_path = "/apis/auth/v2/login"
    page = auth_browser.page

    # The shared runtime uses its public client by default; model Studio configured for the
    # confidential client so this contract exercises the broker-backed browser session.
    _configure_confidential_studio_client(auth_browser, gateway_base_url, studio_url)

    grant_workspace_role(
        auth_idp_runtime.e2e_setup_client(),
        workspace=auth_idp_workspace,
        principal=expected_email,
        roles=["Viewer"],
    )

    with page.expect_response(lambda response: urlparse(response.url).path == login_path) as login_response_info:
        page.goto(studio_url)
    login_response = login_response_info.value
    assert login_response.status in {302, 303, 307, 308}
    authorization_url = urljoin(login_response.url, login_response.headers["location"])

    callback_url = auth_idp_runtime.complete_confidential_authorization(
        authorization_url=authorization_url,
        username=auth_idp_case.provider.interactive_user_username,
        password=auth_idp_case.provider.interactive_user_password,
        tls_config=runtime_tls_config(auth_idp_runtime),
    )
    # Playwright skips the Studio route override on redirect destinations.
    callback = auth_browser.context.request.get(callback_url, max_redirects=0)
    assert callback.status in {302, 303, 307, 308}
    assert urljoin(callback.url, callback.headers["location"]) == studio_url
    page.goto(studio_url)

    user_navigation = page.locator('[data-tour="nav-user"]')
    expect(user_navigation).to_contain_text(expected_email)

    cookies = {cookie["name"]: cookie for cookie in auth_browser.context.cookies(gateway_base_url)}
    session_cookie = cookies["nhx_session"]
    assert session_cookie["httpOnly"] is True
    assert session_cookie["secure"] is True
    assert session_cookie["sameSite"] == "Lax"

    session_url = f"{gateway_base_url}/apis/auth/v2/session"
    session = auth_browser.context.request.get(session_url)
    assert session.status == 200, session.text()
    assert session.json()["email"] == expected_email

    public_ext_authz = auth_browser.context.request.get(
        f"{gateway_base_url}/apis/auth/ext-authz/apis/entities/v2/workspaces/{auth_idp_workspace}"
    )
    assert public_ext_authz.status == 404, public_ext_authz.text()

    attacker = auth_browser.context.new_page()
    attacker.goto(cross_origin_url)
    cross_origin_status = attacker.evaluate(
        """
        async (logoutUrl) => {
            try {
                const response = await fetch(logoutUrl, {
                    method: 'POST',
                    credentials: 'include',
                    headers: {'X-Source': 'NeMo Studio'},
                });
                return response.status;
            } catch (error) {
                if (error instanceof TypeError) return null;
                throw error;
            }
        }
        """,
        f"{gateway_base_url}/apis/auth/v2/logout",
    )
    assert cross_origin_status is None
    attacker.close()

    session_after_attack = auth_browser.context.request.get(session_url)
    assert session_after_attack.status == 200, session_after_attack.text()

    user_navigation.get_by_test_id("nv-dropdown-trigger").click()
    with page.expect_request(
        lambda request: request.method == "POST" and urlparse(request.url).path == "/apis/auth/v2/logout"
    ) as logout_request_info:
        page.get_by_text("Sign Out", exact=True).click()
    logout_request = logout_request_info.value
    assert logout_request.headers["x-source"] == "NeMo Studio"
    logout_response = logout_request.response()
    assert logout_response is not None
    assert logout_response.status == 204

    revoked = auth_browser.context.request.get(session_url)
    assert revoked.status == 401, revoked.text()


def _create_workspace_from_page(page: Page, url: str, name: str) -> int | None:
    return page.evaluate(
        """async ({url, name}) => {
          try {
            const response = await fetch(url, {
              method: 'POST',
              credentials: 'include',
              headers: {'Content-Type': 'application/json', 'X-Source': 'NeMo Studio'},
              body: JSON.stringify({name}),
            });
            return response.status;
          } catch (error) {
            if (error instanceof TypeError) return null;
            throw error;
          }
        }""",
        {"url": url, "name": name},
    )


def test_studio_session_rejects_writes_from_untrusted_same_site_origin(
    auth_idp_case, auth_idp_runtime, auth_browser: AuthBrowser, same_site_origin_url: str
) -> None:
    require_capability(auth_idp_case, "confidential_oidc")
    gateway = auth_idp_runtime.gateway_base_url.rstrip("/")
    page = auth_browser.page
    login_path = "/apis/auth/v2/login"
    session_path = "/apis/auth/v2/session"
    with page.expect_response(lambda response: urlparse(response.url).path == login_path) as login:
        query = urlencode({"client": "confidential", "return_to": session_path})
        page.goto(f"{gateway}{login_path}?{query}")
    response = login.value
    callback_url = auth_idp_runtime.complete_confidential_authorization(
        authorization_url=urljoin(response.url, response.headers["location"]),
        username=auth_idp_case.provider.interactive_user_username,
        password=auth_idp_case.provider.interactive_user_password,
        tls_config=runtime_tls_config(auth_idp_runtime),
    )
    page.goto(callback_url, wait_until="domcontentloaded")
    assert auth_browser.context.request.get(f"{gateway}/apis/auth/v2/session").status == 200

    assert urlparse(gateway).hostname == urlparse(same_site_origin_url).hostname
    sibling_origin = same_site_origin_url
    sibling = auth_browser.context.new_page()
    sibling.goto(sibling_origin)
    assert sibling.evaluate("window.location.origin") == sibling_origin

    workspace_url = f"{gateway}/apis/entities/v2/workspaces"
    create_url = f"{workspace_url}?wait_role_propagation=true"
    trusted_name = f"r2-trusted-{uuid4().hex[:8]}"
    untrusted_name = f"r2-untrusted-{uuid4().hex[:8]}"
    trusted_headers = {"Origin": gateway, "X-Source": "NeMo Studio"}
    try:
        assert _create_workspace_from_page(page, create_url, trusted_name) == 201
        status = _create_workspace_from_page(sibling, create_url, untrusted_name)
        workspaces = auth_browser.context.request.get(workspace_url)
        assert workspaces.status == 200, workspaces.text()
        names = {workspace["name"] for workspace in workspaces.json()["data"]}
        assert trusted_name in names
        assert untrusted_name not in names, (
            f"Untrusted same-site browser write returned {status} and created a workspace"
        )

        reached_gateway = auth_browser.context.request.post(
            create_url, data={"name": untrusted_name}, headers={**trusted_headers, "Origin": sibling_origin}
        )
        assert reached_gateway.status == 403, reached_gateway.text()
        logout = auth_browser.context.request.post(
            f"{gateway}/apis/auth/v2/logout", headers={**trusted_headers, "Origin": sibling_origin}
        )
        assert logout.status == 403, logout.text()
        assert auth_browser.context.request.get(f"{gateway}/apis/auth/v2/session").status == 200
    finally:
        for name in (trusted_name, untrusted_name):
            auth_browser.context.request.delete(f"{workspace_url}/{name}", headers=trusted_headers)
