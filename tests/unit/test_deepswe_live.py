# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0


"""Provider and budget tests use an in-memory HTTP responder. Never call a provider."""

import io
import json
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from sandboxed_gym.runtime import deepswe_policy as p
from sandboxed_gym.runtime import gym_host_runtime as host

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "plugins/nemo-evals/examples"))
from deepswe_gym import live  # noqa: E402

GATEWAY = "https://helix.invalid"
HUB = "https://hub.invalid"
URL = GATEWAY + p.ROUTE


def provider(**changes):
    return SimpleNamespace(
        **(
            dict(
                id="stable",
                name="deepswe-live",
                workspace="deepswe-e2e",
                status="READY",
                host_url=HUB,
                enabled_models=[],
                required_extra_body={"model": p.MODEL},
                api_key_secret_name="deepswe-hub-key",
                default_extra_headers={},
                required_extra_headers={},
                default_extra_body={},
            )
            | changes
        )
    )


def completed(**changes):
    return io.BytesIO(
        json.dumps(
            dict(
                status="completed",
                model=p.MODEL,
                reasoning={"effort": "xhigh"},
                usage={"input_tokens": 4, "output_tokens": 2, "total_tokens": 6},
            )
            | changes
        ).encode()
    )


@pytest.mark.parametrize(
    "changes",
    [
        {"id": "replacement"},
        {"enabled_models": None},
        {"host_url": "https://different.invalid"},
        {"name": "other"},
        {"required_extra_body": {"model": p.MODEL, "reasoning": {}}},
        {"api_key_secret_name": "different"},
        {"status": "ERROR"},
    ],
)
def test_provider_is_persistent_and_dedicated(changes):
    with pytest.raises(ValueError):
        live.validate_provider(provider(**changes), HUB, "stable")


def test_two_runs_same_provider_and_separate_startup(monkeypatch, tmp_path):
    calls = []

    def respond(request, timeout):
        calls.append(request.get_header("X-request-id"))
        assert request.full_url == URL + "/responses" and timeout == 60 and request.method == "POST"
        body = json.loads(request.data)
        assert body["reasoning"] == {"effort": "xhigh"} and body["stream"] is False
        assert body["model"] == p.MODEL and body["max_output_tokens"] == 256
        return completed()

    monkeypatch.setenv("DEEPSWE_CODEX_RUNTIME", str(tmp_path / "runtime"))
    monkeypatch.setenv("NHX_WORK_PATH", str(tmp_path))
    monkeypatch.setenv("GYM_POLICY_API_KEY", "fixture")
    monkeypatch.setattr(p, "_post", respond)
    routes = provider()
    for _ in range(2):
        live.validate_provider(routes, HUB, "stable")
        proof = p.probe(URL, "fixture", p.MODEL, "preflight")
        assert proof["tokens"] == 6 and "fixture" not in str(proof)
    cfg = dict(
        policy_model_name=p.MODEL,
        policy_api_key="${oc.env:GYM_POLICY_API_KEY}",
        policy_base_url=URL,
        model_call_payloads="none",
    )
    with pytest.raises(ValueError):
        host._preflight_policy_credential(cfg)
    host._apply_model_call_capture(cfg, str(tmp_path))
    host._preflight_policy_credential(cfg)
    assert len(set(calls)) == len(calls) == 3
    with pytest.raises(ValueError):
        host._preflight_policy_credential({})
    assert len(calls) == 3


@pytest.mark.parametrize(
    "change",
    [
        dict(status="incomplete"),
        dict(reasoning={"effort": "high"}),
        dict(model="another"),
        dict(usage=None),
        dict(usage={"input_tokens": True, "output_tokens": 2}),
    ],
)
def test_no_retry_and_no_downgrade(monkeypatch, change):
    send = Mock(return_value=completed(**change))
    monkeypatch.setattr(p, "_post", send)
    with pytest.raises(ValueError):
        p.probe(URL, "fixture", p.MODEL, "preflight")
    assert send.call_count == 1


@pytest.mark.parametrize(
    "url",
    [
        GATEWAY + "/v1",
        URL + "?override=1",
        URL.replace("deepswe-live", "another"),
        URL.replace("https", "http"),
        URL.replace("helix", "key@helix"),
    ],
)
def test_route_is_checked_before_delivery(monkeypatch, url):
    send = Mock()
    monkeypatch.setattr(p, "_post", send)
    with pytest.raises(ValueError):
        p.probe(url, "fixture", p.MODEL, "preflight")
    send.assert_not_called()


def test_observe_shared_budget_without_spending(tmp_path):
    path = tmp_path / "balance"
    budget = live.Budget(path, clock=lambda: 1000)
    assert budget.check(30)["state"] == "unknown"
    for at, amount, expected in [
        (0, 0, "unknown"),
        (1100, 5, "unknown"),
        (995, 1, "low"),
        (996, 20, "ok"),
        (999, -1, "exhausted"),
    ]:
        path.write_text(json.dumps(dict(observed_at=at, remaining_usd=amount, low_usd=2)))
        if expected == "exhausted":
            with pytest.raises(live.Exhausted):
                budget.check(30)
        else:
            assert budget.check(30)["state"] == expected
    path.write_text("{}")
    with pytest.raises(live.Exhausted):
        budget.check(30)


def test_budget_events_survive_log_filter_without_emitting_owner_data(tmp_path, capsys):
    from e2e import deepswe as wrapper

    path = tmp_path / "balance"
    events = io.StringIO()
    monitor = wrapper.budget_monitor(path, lambda: 1000, events, "pilot")

    def run():
        print("private diagnostics", file=sys.stderr)
        monitor.check(30)
        for at, amount in [(995, 5), (996, 2), (997, 1), (600, 0), (998, 0)]:
            path.write_text(json.dumps(dict(observed_at=at, remaining_usd=amount, low_usd=2, extra="private")))
            monitor.check(30)
        pytest.fail("exhaustion must stop the driver")

    assert wrapper.report_action(run) == 1
    output = capsys.readouterr()
    assert output.err == "" and json.loads(output.out)["cause"] == "shared_budget_exhausted"
    assert [json.loads(line) for line in events.getvalue().splitlines()] == [
        dict(event="deepswe_budget", run_id="pilot", state=state)
        for state in ("unknown", "ok", "low", "unknown", "exhausted")
    ]


def test_closed_budget_event_stream_cannot_mask_exhaustion(tmp_path):
    from e2e import deepswe as wrapper

    path = tmp_path / "balance"
    path.write_text(json.dumps(dict(observed_at=999, remaining_usd=0, low_usd=1)))
    events = io.StringIO()
    events.close()
    with pytest.raises(live.Exhausted):
        wrapper.budget_monitor(path, lambda: 1000, events, "pilot").check(30)


def test_gateway_certificate_is_private_to_the_approved_host(tmp_path):
    import certifi
    from deepswe_gym.deepswe import GATEWAY_CA, stage_gateway_ca

    bundle = Path(certifi.where()).read_text()
    begin = bundle.index("-----BEGIN CERTIFICATE-----")
    pem = bundle[begin : bundle.index("-----END CERTIFICATE-----", begin)] + "-----END CERTIFICATE-----\n"
    source = tmp_path / "input.pem"
    for extra in (pem, "-----BEGIN PRIVATE KEY-----\nprivate\n-----END PRIVATE KEY-----\n"):
        source.write_text(pem + extra)
        with pytest.raises(ValueError):
            stage_gateway_ca(tmp_path, source)
        assert not (tmp_path / GATEWAY_CA).exists()
    source.write_text(pem)
    stage_gateway_ca(tmp_path, source)
    assert (tmp_path / GATEWAY_CA).read_text() == pem


@pytest.mark.parametrize("packaged", [False, True])
def test_live_submission_contains_only_gateway_reference(packaged):
    request = live.live_request(
        "deepswe-e2e",
        "deepswe-live",
        "pilot",
        "env",
        "tasks",
        "1" * 64,
        3,
        endpoint=GATEWAY,
        secret="deepswe-gateway",
        packaged_gateway_ca=packaged,
    )
    target = request.spec["target"]
    assert target["env_vars"].get("SSL_CERT_FILE") == ("/job/environment/deepswe-gateway-ca.pem" if packaged else None)
    assert target["source"]["instance"] == "deepswe_codex_agent"
    assert target["hydra_params"]["policy_base_url"] == URL
    model = target["hydra_params"]["policy_model"]["responses_api_models"]["openai_model"]
    assert model["request_overrides"] == {"reasoning": {"effort": "xhigh"}}
    assert target["num_repeats"] == 1 and target["bind_resources_server"] is False
    assert target["env_secrets"] == {"GYM_POLICY_API_KEY": "deepswe-e2e/deepswe-gateway"}
    assert "deepswe-hub-key" not in str(request)


@pytest.mark.parametrize("after", [False, True])
def test_budget_blocks_submission_even_after_a_successful_probe(monkeypatch, tmp_path, after):
    from e2e import deepswe as wrapper

    run = Mock(run_id="pilot", job_id=None, submitted=False)
    run.remaining.return_value = 30
    run.clock.return_value = 0
    run.times.start_not_after = 180
    monkeypatch.setenv("DRIVER_NAMESPACE", "fixture")
    from deepswe_gym import execution

    files = Mock()
    monkeypatch.setattr(execution, "FilesClient", files)
    monkeypatch.setattr(execution, "approved_refs", Mock(return_value=[]))
    monkeypatch.setattr(wrapper, "JobsClient", Mock())
    check = Mock(side_effect=[{}, live.Exhausted()] if after else [live.Exhausted()])
    probe = Mock(return_value=dict(request_id="fixture", stage="preflight", tokens=8))
    result = wrapper.execute(
        Mock(),
        run,
        [],
        SimpleNamespace(output_location="output-pilot", spec={}),
        tmp_path / "report",
        live=True,
        check_budget=check,
        before_submit=probe,
        approval_sha="a" * 64,
    )
    assert probe.call_count == int(after) and result["cause"] == "shared_budget_exhausted"
    assert result.get("preflight_tokens") == (8 if after else None)
    run.resolve.assert_not_called()
    run.cancel.assert_not_called()


def test_exhaustion_during_ownership_preserves_results(monkeypatch, tmp_path):
    from e2e import deepswe as wrapper

    run = Mock(run_id="pilot", job_id="job", attempt_id="attempt")
    run.remaining.return_value = 30
    run.wait.side_effect = live.Exhausted()
    monkeypatch.setenv("DRIVER_NAMESPACE", "fixture")
    monkeypatch.setattr(wrapper, "JobsClient", Mock())
    reconcile = Mock(
        return_value=(
            dict(conclusive=2, solved=1, verdict="failed"),
            dict(host_closed=True, episodes_closed=True, episode_counts=dict(agent=3, verifier=2)),
        )
    )
    monkeypatch.setattr(wrapper, "reconcile", reconcile)
    result = wrapper.execute(Mock(), run, [1, 2, 3], None, tmp_path / "report", live=True, check_budget=Mock())
    assert result["cause"] == "shared_budget_exhausted" and result["solved"] == 1
    assert reconcile.call_args.kwargs["failed"] and run.cancel.call_count == 1
    assert run.resolve.call_args.args == (None,)


def test_usage_requires_capture_identity_and_counts_deliveries_separately():
    rid = "1" * 32

    def exchange(i):
        return {
            "model_call_id": str(i),
            "model_ref": {"name": "policy_model"},
            "request": {"model": "gpt-6-luna", "reasoning": {"effort": "xhigh"}},
            "model_operations": [
                {"operation_id": "op" + str(i), "transport_failures": int(i == 0), "http_attempts": 1}
            ],
        }

    captured = [exchange(i) for i in range(3)]
    refs = [
        dict(payload_ref=dict(capture_file=rid + ".capture.jsonl", call_index=i, model_call_id=str(i)))
        for i in range(3)
    ]
    row = {
        "_ng_rollout_id": rid,
        "_nhx_model_calls": captured,
        "_nhx_collector_record": {"ng_model_call_capture": dict(rollout_id=rid, calls=refs)},
    }

    def delivery(i, delivered, tokens):
        return dict(
            request_id=(rid if i < 999 else "2" * 32) + f"-{i:08x}",
            delivered=delivered,
            tokens=tokens,
            model=p.MODEL,
            effort="xhigh",
            provider="deepswe-live",
            cost_usd=None,
        )

    records = [delivery(0, True, None), delivery(1, True, 10), delivery(2, False, None), delivery(999, True, 800)]
    from nemo_evals.jobs.gym_rollouts import audit_row

    result = live.usage([row], records)
    captured[0]["request"]["input"] = "private prompt"
    projected = audit_row(row)
    assert "private prompt" not in str(projected)
    assert live.usage([projected], records) == result
    with pytest.raises(ValueError, match="without capture"):
        live.audit([projected, {"_ng_rollout_id": "2" * 32}], records, {rid})
    assert result["deliveries"] == 2 and result["known_tokens"] == 10
    assert result["transport_failures"] == 1 and result["unresolved"] == 1 and result["cost_usd"] is None
    assert live.usage([row], [])["unresolved"] == 3
    assert (
        live.usage([row], [delivery(0, False, None), delivery(1, True, 9), delivery(2, False, None)])["deliveries"] == 1
    )
    with pytest.raises(ValueError):
        live.usage([row], [records[0] | {"effort": "low"}])
    with pytest.raises(ValueError):
        live.usage([row, row], records)
    with pytest.raises(ValueError):
        live.usage([row], [delivery(i, False, None) for i in range(3)], required_rollouts={rid})
    captured[0]["request"]["reasoning"] = None
    with pytest.raises(ValueError):
        live.usage([row], records)
    captured[0]["response"] = {"model": p.MODEL, "reasoning": {"effort": "xhigh"}}
    assert live.usage([row], records) == result
    captured[0]["response"]["model"] = "wrong"
    with pytest.raises(ValueError):
        live.usage([row], records)
    captured[0]["response"]["model"] = p.MODEL
    captured[0]["request"]["reasoning"] = {"effort": "low"}
    with pytest.raises(ValueError):
        live.usage([row], records)
    captured[0]["request"]["reasoning"] = {"effort": "xhigh"}
    captured[0]["response"]["reasoning"] = {"effort": "low"}
    with pytest.raises(ValueError):
        live.usage([row], records)
    captured[0] = exchange(0)
    refs[0]["payload_ref"]["capture_file"] = "other.capture.jsonl"
    with pytest.raises(ValueError):
        live.usage([row], records)


def test_pending_receipt_does_not_hide_verified_usage_or_pass_the_audit():
    rid = "3" * 32
    call = dict(
        model_call_id="call",
        model_ref={"name": "policy_model"},
        request={"model": "gpt-6-luna", "reasoning": {"effort": "xhigh"}},
        model_operations=[{"operation_id": "op", "http_attempts": 2}],
    )
    ref = dict(capture_file=rid + ".capture.jsonl", call_index=0, model_call_id="call")
    row = {
        "_ng_rollout_id": rid,
        "_nhx_model_calls": [call],
        "_nhx_collector_record": {"ng_model_call_capture": dict(rollout_id=rid, calls=[dict(payload_ref=ref)])},
        "_nhx_startup_probe": {"request_id": "startup", "stage": "startup", "tokens": 9},
    }
    pending = dict(request_id=rid + "-12345678", provider="deepswe-live", delivered=None, tokens=None, cost_usd=None)
    complete = dict(pending, delivered=True, model=p.MODEL, effort="xhigh", tokens=23, cost_usd=0.01)
    with pytest.raises(live.UnresolvedUsage) as error:
        live.audit([row], [pending, complete], {rid})
    assert error.value.evidence == dict(
        deliveries=1,
        known_tokens=23,
        startup_tokens=9,
        unresolved=1,
        transport_failures=0,
        attributed_rollouts=1,
        cost_usd=None,
    )
    for invalid in (dict(pending, tokens=10), dict(pending, provider="other"), dict(pending, effort="low")):
        with pytest.raises(ValueError, match="Unverified"):
            live.audit([row], [invalid, complete], {rid})
    with pytest.raises(ValueError, match="no matching delivery"):
        live.audit([row], [pending, pending], {rid})


def test_failed_model_calls_without_responses_remain_unresolved():
    """Two 3-attempt failures followed by a successful operation in the same rollout."""
    rid = "4" * 32
    refs, calls, records = [], [], []
    for i, attempts in enumerate((3, 3, 1)):
        complete = i == 2
        ref = dict(capture_file=rid + ".capture.jsonl", call_index=i, model_call_id=str(i))
        refs.append(dict(payload_ref=ref))
        op = dict(operation_id=str(i), http_attempts=attempts, outcome="completed" if complete else "failed")
        calls.append(
            dict(
                model_call_id=str(i),
                model_ref={"name": "policy_model"},
                request={"model": "gpt-6-luna"},
                response={"model": p.MODEL, "reasoning": {"effort": "xhigh"}} if complete else None,
                model_operations=[op],
            )
        )
        item: dict[str, object] = dict(
            request_id=f"{rid}-{i:08x}", provider="deepswe-live", delivered=None, tokens=None, cost_usd=None
        )
        if complete:
            item.update(delivered=True, model=p.MODEL, effort="xhigh", tokens=23)
        records.extend(item.copy() for _ in range(attempts))
    row = {
        "_ng_rollout_id": rid,
        "_nhx_model_calls": calls,
        "_nhx_collector_record": {"ng_model_call_capture": dict(rollout_id=rid, calls=refs)},
        "_nhx_startup_probe": {"request_id": "startup", "stage": "startup", "tokens": 9},
    }
    with pytest.raises(live.UnresolvedUsage) as error:
        live.audit([row], records, {rid})
    assert error.value.evidence["unresolved"] == 6
    assert error.value.evidence["known_tokens"] == 23 and error.value.evidence["deliveries"] == 1
    assert error.value.evidence["cost_usd"] is None
    # Do not call a missing response verified, reuse one pending group twice or hide a downgrade.
    for changed in (records[1:], [records[-1] | {"request_id": records[0]["request_id"]}, *records[1:]]):
        with pytest.raises(ValueError, match="Unattributable"):
            live.audit([row], changed, {rid})
    calls[0]["model_operations"][0]["outcome"] = "completed"
    with pytest.raises(ValueError, match="Unattributable"):
        live.audit([row], records, {rid})
