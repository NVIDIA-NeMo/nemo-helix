# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Boundary composition and final-wire request rules; never contact AWS."""

import json
from unittest.mock import Mock
from urllib.parse import unquote

import aiohttp
import boto3
import pytest
from botocore.auth import SigV4Auth
from botocore.awsrequest import AWSRequest
from botocore.credentials import Credentials
from multidict import CIMultiDict
from nemo_helix_plugin.models.backends import ModelProviderBackendType
from nemo_helix_plugin.models.request_path_rewrite import RequestPathRewriteRules
from nhx.core.inference_gateway.api.proxy import fetch_proxy_response, proxy_request
from nhx.core.inference_gateway.backends import provider as backend
from nhx.core.inference_gateway.backends.aws import AWSBackendSession
from nhx.core.inference_gateway.backends.request import NextRequestInfo
from nhx.core.inference_gateway.backends.request_path_rewrite import effective_rules, rewrite_url, select_prefix
from starlette.requests import Request
from werkzeug.wrappers import Response
from yarl import URL

pytestmark = pytest.mark.usefixtures("aws_signing_clock")


@pytest.mark.parametrize(
    "host,prefix,incoming,expected",
    [
        ("", "/openai/v1", "chat/completions", "/openai/v1/chat/completions"),
        ("", "/openai/v1", "v1/chat/completions", "/openai/v1/chat/completions"),
        ("", "/openai/v1", "openai/v1/chat/completions", "/openai/v1/chat/completions"),
        ("", "/openai/v1", "anthropic/v1/messages", "/openai/v1/anthropic/v1/messages"),
        ("/proxy/v1", "/openai/v1", "v1/chat", "/proxy/v1/openai/v1/chat"),
        ("/proxy/openai", "/openai/v1", "v1/chat", "/proxy/openai/v1/chat"),
        ("/proxy/openai/v1", "/openai/v1", "openai/v1/chat", "/proxy/openai/v1/chat"),
        ("/proxy/v1", "", "v1/chat", "/proxy/v1/chat"),
        ("/proxy", "", "v1/chat", "/proxy/v1/chat"),
        ("/a/b/a", "/a/b", "b/a/op", "/a/b/a/op"),
        ("/a/b", "/b/c", "a/b/c/op", "/a/b/c/a/b/c/op"),
        ("/openai/v1/proxy", "/openai/v1", "chat", "/openai/v1/proxy/openai/v1/chat"),
        ("/proxy/v1", "/V1", "v1/chat", "/proxy/v1/V1/v1/chat"),
        ("/prefixv1", "/v1", "v1ish/chat", "/prefixv1/v1/v1ish/chat"),
        ("/proxy/", "/v1/", "/v1/chat/", "/proxy/v1/chat/"),
        ("/proxy", "/v1", "", "/proxy/v1"),
        ("/proxy", "/v1", "/", "/proxy/v1/"),
        ("", "", "", "/"),
        ("/proxy", "/v1", "v1/id%2Fpart%252Fend/", "/proxy/v1/id%2Fpart%252Fend/"),
        ("/v%31", "/v1", "v1/a%2fb", "/v1/a%2fb"),
        ("/proxy", "/v1", "v1/a//b", "/proxy/v1/a//b"),
    ],
)
def test_rewrite_url_three_source_boundary_order(host, prefix, incoming, expected):
    assert rewrite_url("https://upstream.example" + host, prefix, incoming) == "https://upstream.example" + expected


def test_rewrite_url_retains_endpoint_query():
    assert rewrite_url("https://example/proxy?token=a%2Fb&token=c", "/v1", "chat") == (
        "https://example/proxy/v1/chat?token=a/b&token=c"
    )


@pytest.mark.parametrize(
    "model,expected",
    [
        ("vendor.exact", "/first"),
        ("vendor.other", "/first"),
        ("Vendor.exact", "/default"),
        ("other", "/exact"),
        ("other2", "/default"),
        (None, "/default"),
        (13, "/default"),
    ],
)
def test_select_prefix_first_match_not_specificity(model, expected):
    rules = RequestPathRewriteRules.model_validate(
        {
            "default_prefix": "/default",
            "model_prefix_overrides": [
                {"model_pattern": "vendor.*", "prefix": "/first"},
                {"model_pattern": "vendor.exact", "prefix": "/later"},
                {"model_pattern": "other", "prefix": "/exact"},
            ],
        }
    )
    assert select_prefix(rules, model) == expected


@pytest.mark.parametrize(
    "pattern,model,matches",
    [("a?c", "abc", True), ("a[bc]", "ab", True), ("a[!bc]", "ad", True), ("*", "", True), ("abc", "ABC", False)],
)
def test_shell_globs(pattern, model, matches):
    rules = RequestPathRewriteRules.model_validate(
        {"model_prefix_overrides": [{"model_pattern": pattern, "prefix": "/match"}]}
    )
    assert select_prefix(rules, model) == ("/match" if matches else "")


@pytest.mark.parametrize("backend_type", list(ModelProviderBackendType))
def test_explicit_empty_rules_replace_all_backend_defaults(backend_type):
    rules = RequestPathRewriteRules()
    assert effective_rules(backend_type, rules) is rules
    assert select_prefix(rules, "openai.gpt-5.5") == ""
    if backend_type == ModelProviderBackendType.GENERIC_HTTP:
        assert effective_rules(backend_type, None) is None


@pytest.mark.parametrize(
    "model,expected",
    [
        (None, ""),
        ("unknown", ""),
        ("openai.gpt-oss-120b-1:0", "/openai/v1"),
        ("global.openai.gpt-5.5", "/openai/v1"),
        ("us.anthropic.claude", "/anthropic/v1"),
        ("arn:aws:bedrock:model/anthropic.claude", ""),
    ],
)
def test_runtime_defaults(model, expected):
    rules = effective_rules(ModelProviderBackendType.AWS_BEDROCK_RUNTIME, None)
    assert rules is not None
    assert select_prefix(rules, model) == expected


@pytest.mark.parametrize(
    "model,expected",
    [
        (None, "/v1"),
        ("openai.gpt-oss-120b", "/v1"),
        ("openai.gpt-5.5", "/openai/v1"),
        ("google.gemma-4-31b", "/openai/v1"),
        ("google.gemma-3-27b", "/v1"),
        ("xai.grok-4.3", "/openai/v1"),
        ("anthropic.claude", "/anthropic/v1"),
    ],
)
def test_mantle_defaults(model, expected):
    rules = effective_rules(ModelProviderBackendType.AWS_BEDROCK_MANTLE, None)
    assert rules is not None
    assert select_prefix(rules, model) == expected


@pytest.fixture
def aws(monkeypatch):
    session = boto3.Session(
        aws_access_key_id="SYNTHETICKEY",
        aws_secret_access_key="synthetic-secret",
        aws_session_token="synthetic-token",
        region_name="us-west-2",
    )
    monkeypatch.setattr("nhx.core.inference_gateway.backends.aws.Session", lambda: session)
    aws = AWSBackendSession()
    monkeypatch.setattr(backend, "aws_session", aws)
    monkeypatch.setattr("nhx.core.inference_gateway.api.v2.providers.aws_session", aws)
    yield aws
    aws._close()


def configure(model_cache, kind, rules):
    info = model_cache.get_from_provider("default", "ollama")
    p = info.model_provider
    p.backend_type = ModelProviderBackendType(kind)
    p.host_url = None
    p.api_key_secret_name = None
    config = (
        {"host_url": "https://upstream.example/deploy"}
        if kind == "generic_http"
        else {"endpoint_url": "https://upstream.example/deploy", "region": "us-west-2"}
    )
    p = type(p).model_validate({**p.model_dump(), "backend_config": config, "request_path_rewrite_rules": rules})
    info.model_provider = p
    model_cache.rebuild_model_entity_map()
    return p


@pytest.mark.parametrize("kind", ["generic_http", "aws_bedrock_runtime", "aws_bedrock_mantle"])
@pytest.mark.parametrize("route", ["provider", "model", "openai"])
def test_routes_use_upstream_model_and_sign_final_encoded_wire(
    client, model_cache, mock_proxy_client, aws, kind, route
):
    p = configure(model_cache, kind, None)
    served = p.served_models[0]
    p.request_path_rewrite_rules = RequestPathRewriteRules.model_validate(
        {
            "default_prefix": "/wrong",
            "model_prefix_overrides": [{"model_pattern": served.served_model_name, "prefix": "/custom/v1"}],
        }
    )
    p.required_extra_headers = {"X-Final": "yes"}
    p.default_extra_body = {"temperature": 0.1, "max_tokens": 10}
    p.required_extra_body = {"temperature": 0.25}
    if route == "provider":
        url = "/v2/workspaces/default/provider/ollama/-/"
        model = served.served_model_name
    else:
        workspace, name = served.model_entity_id.split("/", 1)
        url = f"/v2/workspaces/{workspace}/" + ("openai/-/" if route == "openai" else f"model/{name}/-/")
        model = served.model_entity_id
    response = client.post(
        url + "v1/chat/completions/id%2Fpart%252Fend/?q=a%2Fb&q=c%25", json={"model": model, "temperature": 1}
    )
    assert response.status_code == 200, response.text
    sent = mock_proxy_client.request.call_args.kwargs
    assert (
        str(sent["url"])
        == "https://upstream.example/deploy/custom/v1/chat/completions/id%2Fpart%252Fend/?q=a%2Fb&q=c%25"
    )
    assert sent["params"] == {}
    assert json.loads(sent["data"]) == {"model": served.served_model_name, "temperature": 0.25, "max_tokens": 10}
    assert sent["headers"]["X-Final"] == "yes"
    if kind != "generic_http":
        assert sent["headers"]["X-Amz-Date"] == "20260101T000000Z"
        service = "bedrock" if kind == "aws_bedrock_runtime" else "bedrock-mantle"
        signed = AWSRequest(
            method="POST",
            url=str(sent["url"]),
            data=sent["data"],
            headers={key: value for key, value in sent["headers"].items() if key.lower() != "authorization"},
        )
        # Recompute at the wire timestamp, not wall time (which may cross a second).
        signed.context["timestamp"] = sent["headers"]["X-Amz-Date"]
        signer = SigV4Auth(Credentials("SYNTHETICKEY", "synthetic-secret", "synthetic-token"), service, "us-west-2")
        signature = signer.signature(signer.string_to_sign(signed, signer.canonical_request(signed)), signed)
        assert sent["headers"]["Authorization"].endswith("Signature=" + signature)
        assert sent["allow_redirects"] is False


@pytest.mark.parametrize("kind", ["generic_http", "aws_bedrock_runtime", "aws_bedrock_mantle"])
@pytest.mark.parametrize("rules,expected", [(None, None), ({}, ""), ({"default_prefix": "/override"}, "/override")])
def test_provider_omission_vs_replacement(client, model_cache, mock_proxy_client, aws, kind, rules, expected):
    configure(model_cache, kind, rules)
    response = client.post(
        "/v2/workspaces/default/provider/ollama/-/chat/completions", json={"model": "openai.gpt-5.5"}
    )
    assert response.status_code == 200
    if expected is None:
        expected = "" if kind == "generic_http" else "/openai/v1"
    assert (
        str(mock_proxy_client.request.call_args.kwargs["url"])
        == f"https://upstream.example/deploy{expected}/chat/completions"
    )


@pytest.mark.parametrize("payload", [{}, {"model": 3}, {"model": "unknown"}])
def test_no_model_uses_only_default(client, model_cache, mock_proxy_client, payload):
    configure(
        model_cache,
        "generic_http",
        {"default_prefix": "/custom", "model_prefix_overrides": [{"model_pattern": "*", "prefix": "/matched"}]},
    )
    result = client.post("/v2/workspaces/default/provider/ollama/-/native/id%2Fpart/invoke", json=payload)
    assert result.status_code == 200
    prefix = "matched" if isinstance(payload.get("model"), str) else "custom"
    assert (
        str(mock_proxy_client.request.call_args.kwargs["url"])
        == f"https://upstream.example/deploy/{prefix}/native/id%2Fpart/invoke"
    )
    assert json.loads(mock_proxy_client.request.call_args.kwargs["data"]) == payload


def test_required_model_override_selects_final_model(client, model_cache, mock_proxy_client):
    p = configure(
        model_cache, "generic_http", {"model_prefix_overrides": [{"model_pattern": "required", "prefix": "/chosen"}]}
    )
    p.required_extra_body = {"model": "required"}
    result = client.post("/v2/workspaces/default/provider/ollama/-/chat", json={"model": "incoming"})
    assert result.status_code == 200
    sent = mock_proxy_client.request.call_args.kwargs
    assert str(sent["url"]) == "https://upstream.example/deploy/chosen/chat"
    assert json.loads(sent["data"]) == {"model": "required"}


async def test_middleware_path_replacement_does_not_restore_old_encoded_suffix(model_cache):
    p = configure(model_cache, "generic_http", {"default_prefix": "/v1"})
    request = Request(
        {
            "type": "http",
            "method": "POST",
            "path": "/provider/p/-/v1/old/part",
            "raw_path": b"/provider/p/-/v1/old%2Fpart",
            "query_string": b"",
            "headers": [],
        }
    )
    prepared = await backend.build_provider_request(request, p, "v1/new%2Fpart", body={})
    assert prepared.url == "https://upstream.example/deploy/v1/new%2Fpart"


@pytest.mark.parametrize("kind", ["generic_http", "aws_bedrock_runtime", "aws_bedrock_mantle"])
@pytest.mark.parametrize("rules", [{}, {"default_prefix": "/v1"}])
@pytest.mark.parametrize(
    "replacement,sent",
    [
        ("v2/a b", "v2/a%20b"),
        ("v2/a%20b", "v2/a%20b"),
        ("v2/new%2Fpart", "v2/new%2Fpart"),
        ("v2/100%", "v2/100%25"),
        ("v2/café", "v2/caf%C3%A9"),
    ],
)
async def test_middleware_path_is_encoded_once(model_cache, aws, kind, rules, replacement, sent):
    p = configure(model_cache, kind, rules)
    prepared = await backend.build_provider_request(proxy_request_scope("v1/old", b"v1/old"), p, replacement, body={})
    assert prepared.url == f"https://upstream.example/deploy{rules.get('default_prefix', '')}/{sent}"


@pytest.mark.parametrize("kind", ["generic_http", "aws_bedrock_runtime", "aws_bedrock_mantle"])
async def test_unchanged_path_keeps_the_callers_bytes(model_cache, aws, kind):
    p = configure(model_cache, kind, {})
    request = proxy_request_scope("v1/a/b/A", b"v1/a%2fb/%41")
    prepared = await backend.build_provider_request(request, p, "v1/a/b/A", body={})
    assert prepared.url == "https://upstream.example/deploy/v1/a%2fb/%41"


@pytest.mark.parametrize("kind", ["generic_http", "aws_bedrock_runtime", "aws_bedrock_mantle"])
def test_discovery_ignores_rules(client, model_cache, mock_proxy_client, mock_proxy_response, aws, monkeypatch, kind):
    from unittest.mock import AsyncMock

    p = configure(model_cache, kind, {"default_prefix": "/not-discovery"})
    discovery = AsyncMock(return_value=["example"])
    monkeypatch.setattr("nhx.core.inference_gateway.api.v2.providers.discover_served_models", discovery)
    mock_proxy_response._body = [b'{"object":"list","data":[{"id":"example"}]}']
    result = client.get("/v2/workspaces/default/provider/ollama/-/v1/models")
    assert result.status_code == 200, result.text
    if kind == "aws_bedrock_runtime":
        discovery.assert_awaited_once_with(p, aws)
        mock_proxy_client.request.assert_not_called()
    else:
        expected = "https://upstream.example/" + ("deploy/" if kind == "generic_http" else "") + "v1/models"
        assert str(mock_proxy_client.request.call_args.kwargs["url"]) == expected


@pytest.mark.parametrize("rules", [None, {}, {"default_prefix": "/v1"}])
async def test_http_rules_preserve_secret_auth_precedence_raw_body_and_query(model_cache, rules):
    p = configure(model_cache, "generic_http", rules)
    p.backend_config.host_url = "https://upstream.example/deploy?fixed=a%2Fb"
    p.backend_config.auth_header_format = "X-Provider-Key: <auth_secret>"
    p.required_extra_headers = {"X-Provider-Key": "not-the-secret"}

    async def receive():
        return {"type": "http.request", "body": b"not-json", "more_body": False}

    request = Request(
        {
            "type": "http",
            "method": "POST",
            "path": "/provider/p/-/v1/part/end",
            "raw_path": b"/provider/p/-/v1/part%2Fend",
            "query_string": b"q=a+b&q=%2f%25",
            "headers": [(b"authorization", b"Bearer caller")],
        },
        receive,
    )
    prepared = await backend.build_provider_request(request, p, "v1/part/end", secret_value="provider-secret")
    # Rule-free paths keep legacy joining/decoding, but query handling is identical.
    suffix = "part/end" if rules is None else "part%2Fend"
    assert prepared.url == f"https://upstream.example/deploy/v1/{suffix}?fixed=a/b&q=a+b&q=%2f%25"
    assert prepared.body == b"not-json"
    assert prepared.headers["X-Provider-Key"] == "provider-secret"
    assert "Authorization" not in prepared.headers
    assert prepared.query_params == {}


def proxy_request_scope(suffix: str, raw_suffix: bytes, query: bytes = b"") -> Request:
    return Request(
        {
            "type": "http",
            "method": "POST",
            "path": "/provider/p/-/" + suffix,
            "raw_path": b"/provider/p/-/" + raw_suffix,
            "query_string": query,
            "headers": [],
        }
    )


@pytest.mark.parametrize("kind", ["generic_http", "aws_bedrock_runtime", "aws_bedrock_mantle"])
@pytest.mark.parametrize("route", ["provider", "model", "openai"])
def test_routes_preserve_unchanged_leading_encoded_slash(client, model_cache, mock_proxy_client, aws, kind, route):
    p = configure(model_cache, kind, {"default_prefix": "/v1"})
    served = p.served_models[0]
    workspace, name = served.model_entity_id.split("/", 1)
    url = {
        "provider": "/v2/workspaces/default/provider/ollama/-/",
        "model": f"/v2/workspaces/{workspace}/model/{name}/-/",
        "openai": f"/v2/workspaces/{workspace}/openai/-/",
    }[route]
    result = client.post(
        url + "%2Fpart%252Fend/", json={"model": served.model_entity_id if route != "provider" else "example"}
    )
    assert result.status_code == 200, result.text
    assert str(mock_proxy_client.request.call_args.kwargs["url"]) == (
        "https://upstream.example/deploy/v1/%2Fpart%252Fend/"
    )


@pytest.mark.parametrize("kind", ["generic_http", "aws_bedrock_runtime", "aws_bedrock_mantle"])
@pytest.mark.parametrize("replacement", ["part", "//part", "/different%2Fpart"])
async def test_middleware_replacing_leading_slash_wins(model_cache, aws, kind, replacement):
    p = configure(model_cache, kind, {"default_prefix": "/v1"})
    request = proxy_request_scope("/part", b"%2Fpart")
    prepared = await backend.build_provider_request(request, p, replacement, body={})
    assert prepared.url == "https://upstream.example/deploy/v1/" + replacement.lstrip("/")


@pytest.mark.parametrize("kind", ["generic_http", "aws_bedrock_runtime", "aws_bedrock_mantle"])
async def test_endpoint_preparation_does_not_requote_incoming_path(model_cache, aws, kind):
    p = configure(model_cache, kind, {"default_prefix": "/v1"})
    endpoint = "https://bücher.example/my gateway/café/already%20quoted/reserved%2Fpart/v%31"
    if kind == "generic_http":
        p.backend_config.host_url = endpoint
    else:
        p.backend_config.endpoint_url = endpoint
    request = proxy_request_scope("v1/a/b/c%2Fend", b"v1/a%2fb/c%252Fend")
    prepared = await backend.build_provider_request(request, p, "v1/a/b/c%2Fend", body={})
    assert prepared.url == (
        "https://xn--bcher-kva.example/my%20gateway/caf%C3%A9/already%20quoted/reserved%2Fpart/v1/a%2fb/c%252Fend"
    )
    if kind != "generic_http":
        assert prepared.headers["Host"] == "xn--bcher-kva.example"


@pytest.mark.parametrize("rules", [None, {}, {"default_prefix": "/v1"}])
@pytest.mark.parametrize("transport", ["proxy", "fetch"])
async def test_http_query_and_endpoint_encoding_on_actual_wire(model_cache, httpserver, rules, transport):
    """Exercise real aiohttp serialization, not just the URL supplied to a mocked client."""
    p = configure(model_cache, "generic_http", rules)
    p.backend_config.host_url = httpserver.url_for("/my gateway/café/already%20quoted/part%2Fend/v1") + (
        "?fixed=a%2Fb&fixed=c&empty="
    )
    query = b"q=a+b&q=%2f%25&bare&blank=&sig=a%26b%3Dc&encoded=%41"
    request = proxy_request_scope("v1/item/part%2Fend/", b"v1/item%2fpart%252Fend/", query)
    prepared = await backend.build_provider_request(request, p, "v1/item/part%2Fend/", body={})
    suffix = "item/part%2Fend/" if rules is None else "item%2fpart%252Fend/"
    expected = (
        "/my%20gateway/caf%C3%A9/already%20quoted/part%2Fend/v1/"
        + suffix
        + "?fixed=a/b&fixed=c&empty=&"
        + query.decode("ascii")
    )
    seen = []

    def respond(incoming):
        seen.append(incoming.environ["RAW_URI"])
        return Response(b'{"ok":true}', content_type="application/json")

    httpserver.expect_request(unquote(expected.split("?", 1)[0])).respond_with_handler(respond)
    async with aiohttp.ClientSession() as http_client:
        if transport == "fetch":
            result, _, status = await fetch_proxy_response(http_client, prepared)
            assert result == {"ok": True}
            assert status == 200
        else:
            result = await proxy_request(http_client, prepared)
            chunks = [chunk async for chunk in result.body_iterator]
            assert chunks == [b'{"ok":true}']
            assert result.status_code == 200
    assert seen == [expected]
    assert prepared.query_params == {}


@pytest.mark.parametrize("rules", [None, {}, {"default_prefix": "/v1"}])
@pytest.mark.parametrize("method", ["GET", "POST"])
def test_http_query_forwarding_does_not_depend_on_rules(client, model_cache, mock_proxy_client, rules, method):
    p = configure(model_cache, "generic_http", rules)
    p.backend_config.host_url = "https://upstream.example/deploy/v1?fixed=a%2Fb&fixed=c"
    result = client.request(
        method,
        "/v2/workspaces/default/provider/ollama/-/v1/models?q=a+b&q=%2f%25&bare&blank=",
        **({"json": {}} if method == "POST" else {}),
    )
    assert result.status_code == 200, result.text
    sent = mock_proxy_client.request.call_args.kwargs
    assert str(sent["url"]) == (
        "https://upstream.example/deploy/v1/models?fixed=a/b&fixed=c&q=a+b&q=%2f%25&bare&blank="
    )
    assert sent["params"] == {}


@pytest.mark.parametrize("rules", [{}, {"default_prefix": "/custom"}])
async def test_default_only_rules_do_not_reparse_body(model_cache, monkeypatch, rules):
    p = configure(model_cache, "generic_http", rules)
    parser = Mock(side_effect=AssertionError("Body must not be reparsed without model overrides"))
    # Replace this module's binding only; generic_http still serializes the supplied body.
    monkeypatch.setattr(backend, "json", Mock(loads=parser))
    request = proxy_request_scope("chat", b"chat")
    prepared = await backend.build_provider_request(request, p, "chat", body={"model": "ignored"})
    parser.assert_not_called()
    assert prepared.url == "https://upstream.example/deploy" + rules.get("default_prefix", "") + "/chat"
    assert prepared.body is not None
    assert json.loads(prepared.body) == {"model": "ignored"}


@pytest.mark.parametrize("rules", [None, {}, {"default_prefix": "/v1"}])
@pytest.mark.parametrize("transport", [proxy_request, fetch_proxy_response])
async def test_error_logs_exclude_url_credentials_and_query(
    model_cache, mock_proxy_client, mock_proxy_response, caplog, rules, transport
):
    from fastapi import HTTPException

    p = configure(model_cache, "generic_http", rules)
    p.backend_config.host_url = str(
        URL("https://upstream.example/deploy?fixed=endpoint-secret").with_user("url-user").with_password("url-password")
    )
    request = proxy_request_scope("v1/chat", b"v1/chat", b"token=caller-secret&token=another-secret")
    prepared = await backend.build_provider_request(request, p, "v1/chat", body={})
    mock_proxy_response.status = 500
    with pytest.raises(HTTPException):
        await transport(mock_proxy_client, prepared)
    assert "https://upstream.example/deploy/v1/chat" in caplog.text
    for secret in ("url-user", "url-password", "endpoint-secret", "caller-secret", "another-secret"):
        assert secret not in caplog.text
    sent_url = str(mock_proxy_client.request.call_args.kwargs["url"])
    assert "url-user:url-password@" in sent_url
    assert "?fixed=endpoint-secret&token=caller-secret&token=another-secret" in sent_url


@pytest.mark.parametrize(
    "endpoint,suffix,expected",
    [
        ("https://example/proxy/v1", "v1/chat", "https://example/proxy/v1/chat"),
        ("https://example/proxy/openai", "openai/chat", "https://example/proxy/openai/openai/chat"),
        ("https://example/v1", "v1", "https://example/v1/v1"),
        ("https://example/v1", "", "https://example/v1/"),
    ],
)
async def test_rule_free_http_keeps_legacy_path_joining(model_cache, endpoint, suffix, expected):
    p = configure(model_cache, "generic_http", None)
    p.backend_config.host_url = endpoint
    prepared = await backend.build_provider_request(proxy_request_scope(suffix, suffix.encode()), p, suffix, body={})
    assert prepared.url == expected


@pytest.mark.parametrize(
    "url,expected",
    [
        (
            str(
                URL("https://[::1]:8443/v1?key=secret#private")
                .with_user("synthetic-user")
                .with_password("synthetic-password")
            ),
            "https://[::1]:8443/v1",
        ),
        (
            str(
                URL("https://example/v1/a%2Fb?key=secret")
                .with_user("synthetic-user")
                .with_password("synthetic@password")
            ),
            "https://example/v1/a%2Fb",
        ),
        ("https://[invalid/?key=secret", "generic_http"),
        ("not-a-host?key=secret", "generic_http"),
    ],
)
def test_error_log_target_keeps_only_destination_and_path(url, expected):
    prepared = NextRequestInfo(url=url, body=None, headers=CIMultiDict(), method="GET", query_params={})
    assert backend.error_log_target(prepared) == expected
    assert prepared.url == url
