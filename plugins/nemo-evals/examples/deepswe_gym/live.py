# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0


"""A persistent provider and one shared read-only budget. Never manage the Hub credential."""

import json
import math
import re
import time
from collections import Counter
from datetime import UTC, datetime

from nemo_evals.filesets import FilesetRef
from nemo_evals.jobs.agent_spec import GymAgentSource, GymRunnerTarget
from nemo_helix_plugin.client.types import RetryPolicy
from nemo_helix_plugin.models.client import ModelsClient
from nhx_evals_sdk.values import SecretRef
from sandboxed_gym.runtime.deepswe_policy import MODEL, ROUTE, probe, require_origin

from .deepswe import GATEWAY_CA, DeadlineBudget
from .submit import WORKSPACE, build_request


def validate_provider(provider, hub, provider_id):
    if (
        not provider_id
        or provider.id != provider_id
        or provider.name != "deepswe-live"
        or provider.workspace != WORKSPACE
        or provider.status != "READY"
        or provider.host_url.rstrip("/") != require_origin(hub)
        or provider.enabled_models != []
        or provider.api_key_secret_name != "deepswe-hub-key"
        or provider.required_extra_body != {"model": MODEL}
        or provider.default_extra_body
        or provider.required_extra_headers
        or provider.default_extra_headers
    ):
        raise ValueError("Unapproved DeepSWE provider configuration")


def live_request(
    workspace,
    profile,
    run_id,
    environment,
    suite,
    approved,
    concurrency,
    budget=DeadlineBudget(),
    *,
    endpoint,
    secret,
    packaged_gateway_ca=False,
    start_not_after=None,
    output_location=None,
):
    if secret == "deepswe-hub-key" or "/" in secret:
        raise ValueError("Expected a workspace gateway credential")
    url = require_origin(endpoint) + ROUTE
    host_env = {"NHX_GYM_ENVIRONMENT_SHA256": approved, "DEEPSWE_CODEX_RUNTIME": "/job/work/runtime"}
    if packaged_gateway_ca:
        host_env["SSL_CERT_FILE"] = f"/job/environment/{GATEWAY_CA}"
    target = GymRunnerTarget(
        source=GymAgentSource(component="codex_agent", instance="deepswe_codex_agent"),
        environment=FilesetRef(root=f"{workspace}/{environment}"),
        bind_resources_server=False,
        model_type="openai_model",
        num_repeats=1,
        concurrency=concurrency,
        start_not_after=datetime.fromtimestamp(start_not_after, UTC) if start_not_after is not None else None,
        startup_timeout_s=budget.host_bootstrap_s,
        collection_timeout_s=budget.collection_window_s,
        env_vars=host_env,
        env_secrets={"GYM_POLICY_API_KEY": SecretRef(root=f"{workspace}/{secret}")},
        hydra_params=dict(
            policy_base_url=url,
            policy_model_name=MODEL,
            policy_api_key="${oc.env:GYM_POLICY_API_KEY}",
            use_absolute_ip=True,
            absolute_ip_server_types=["responses_api_models"],
            model_call_payloads="none",
            # Codex can send reasoning=null for model names outside its bundled catalog.
            policy_model={
                "responses_api_models": {
                    "openai_model": {"port": 21001, "request_overrides": {"reasoning": {"effort": "xhigh"}}}
                }
            },
        ),
    )
    return build_request(workspace, profile, run_id, suite, target, output_location)


class Exhausted(RuntimeError):
    """An active owned Job must be cancelled and reconciled."""


class Budget:
    """Observe the owner's read-only snapshot. A balance change never measures run cost."""

    def __init__(self, path, *, clock=time.time, on_change=None):
        self.on_change = on_change
        self._last_state = None
        self.path = path
        self.clock = clock
        self.latest = {"state": "unknown"}

    def check(self, _timeout):
        if self.latest["state"] == "exhausted":
            raise Exhausted
        self.latest = {"state": "unknown"}
        try:
            sample = json.loads(self.path.read_bytes())
            at, amount, low = (sample[k] for k in ("observed_at", "remaining_usd", "low_usd"))
            if (
                all(type(x) in (int, float) and math.isfinite(x) for x in (at, amount, low))
                and low >= 0
                and 0 <= self.clock() - at <= 300
            ):
                self.latest = dict(
                    state="exhausted" if amount <= 0 else "low" if amount <= low else "ok", observed_at=at
                )
        except (OSError, KeyError, TypeError, ValueError, OverflowError):
            pass
        state = self.latest["state"]
        if state != self._last_state and self.on_change is not None:
            try:
                self.on_change(state)
            except (OSError, ValueError):
                # A closed log stream must never prevent cancellation.
                pass
            else:
                self._last_state = state
        if state == "exhausted":
            raise Exhausted
        return self.latest


def preflight(client, request, env, budget, timeout):
    models = ModelsClient.from_client(client).with_options(timeout=timeout, retry=RetryPolicy(max_retries=0))
    provider = models.get_provider(workspace=WORKSPACE, name="deepswe-live").data()
    validate_provider(provider, env["DEEPSWE_HUB_ORIGIN"], env["DEEPSWE_PROVIDER_ID"])
    url = request.spec["target"]["hydra_params"]["policy_base_url"]
    if models.get_provider_route_openai_url(provider) != url:
        raise ValueError("Provider route differs from submitted route")
    budget.check(timeout)
    return probe(url, env["DEEPSWE_GATEWAY_TOKEN"], MODEL, "preflight")


def _operations(row, pending_sizes):
    rid = row.get("_ng_rollout_id")
    capture = (row.get("_nhx_collector_record") or {}).get("ng_model_call_capture", {})
    calls = row.get("_nhx_model_calls", [])
    if (
        not isinstance(rid, str)
        or not re.fullmatch("[a-f0-9]{32}", rid)
        or capture.get("rollout_id") != rid
        or capture.get("gaps")
        or not calls
    ):
        raise ValueError("Incomplete private capture")
    for index, (entry, raw) in enumerate(zip(capture["calls"], calls, strict=True)):
        expected = dict(capture_file=rid + ".capture.jsonl", call_index=index, model_call_id=raw["model_call_id"])
        request = raw.get("request") or {}
        # Capture precedes Gym's upstream override. For an omitted effort require
        # positive evidence from the corresponding Luna response.
        requested = (request.get("reasoning") or {}).get("effort")
        response = raw.get("response") or {}
        effective = (response.get("reasoning") or {}).get("effort")
        if (
            entry.get("payload_ref") != expected
            or not raw["model_call_id"]
            or (raw.get("model_ref") or {}).get("name") != "policy_model"
            or request.get("model") != "gpt-6-luna"
            or requested not in (None, "xhigh")
            or effective not in (None, "xhigh")
            or not raw.get("model_operations")
        ):
            raise ValueError("Unattributable or downgraded model call")
        if requested is None and (response.get("model") != MODEL or effective != "xhigh"):
            # Keep counters on a failed audit only. Each missing response must have a distinct
            # all-pending request group in this rollout. No pending group can pass audit().
            for op in raw["model_operations"]:
                n = op.get("http_attempts")
                if response or op.get("outcome") != "failed" or type(n) is not int or pending_sizes[n] <= 0:
                    raise ValueError("Unattributable or downgraded model call")
                pending_sizes[n] -= 1
        yield from raw["model_operations"]


def usage(rows, deliveries, *, required_rollouts=None):
    """Gym emits <rollout>-<8 hex> in X-Request-Id. Its internal operation UUID stays private."""
    evidence = {}
    for item in deliveries:
        match = re.fullmatch("([a-f0-9]{32})-[a-f0-9]{8}", item["request_id"])
        if match:
            evidence.setdefault(match[1], {}).setdefault(item["request_id"], []).append(item)
    seen = set()
    attributed = set()
    confirmed = known = unknown = failures = 0
    cost = 0.0
    cost_known = True
    for row in rows:
        rid = row["_ng_rollout_id"]
        calls = evidence.get(rid, {})
        attempts = []
        pending_sizes = Counter(
            len(group) for group in calls.values() if all(item.get("delivered") is None for item in group)
        )
        for operation in _operations(row, pending_sizes):
            key = operation["operation_id"]
            if not key or key in seen:
                raise ValueError("Duplicate model operation")
            seen.add(key)
            failures += operation.get("transport_failures") or 0
            count = operation.get("http_attempts")
            if type(count) is not int or count < 1:
                unknown += 1
            else:
                attempts.append(count)
        # One request ID per HTTP retry loop. An interrupted delivery and a
        # subsequent Codex retry are separate calls on the same rollout.
        sizes = [len(group) for group in calls.values()]
        if len(sizes) > len(attempts) or any(
            a > b for a, b in zip(sorted(sizes, reverse=True), sorted(attempts, reverse=True), strict=False)
        ):
            raise ValueError("Unexpected provider deliveries")
        unknown += sum(attempts) - sum(sizes)
        for group in calls.values():
            for item in group:
                # The relay reserves an attempt before dispatch. An interrupted response is
                # neither proof of delivery nor evidence that a later retry was the only charge.
                if (
                    item.get("provider") == "deepswe-live"
                    and "delivered" in item
                    and item["delivered"] is None
                    and all(item.get(field) is None for field in ("model", "effort", "tokens", "cost_usd"))
                ):
                    unknown += 1
                    continue
                if (
                    item.get("provider") != "deepswe-live"
                    or item.get("model") != MODEL
                    or item.get("effort") != "xhigh"
                    or type(item.get("delivered")) is not bool
                ):
                    raise ValueError("Unverified effective model or delivery")
                if not item["delivered"]:
                    continue
                attributed.add(rid)
                confirmed += 1
                tokens = item.get("tokens")
                if type(tokens) is int and tokens >= 0:
                    known += tokens
                else:
                    unknown += 1
                charge = item.get("cost_usd")
                if type(charge) in (int, float) and math.isfinite(charge) and charge >= 0:
                    cost += charge
                else:
                    cost_known = False
    if required_rollouts and not required_rollouts <= attributed:
        raise ValueError("A scored task has no matching delivery")
    return dict(
        deliveries=confirmed,
        known_tokens=known,
        unresolved=unknown,
        transport_failures=failures,
        attributed_rollouts=len(attributed),
        cost_usd=cost if confirmed and cost_known and not unknown else None,
    )


class UnresolvedUsage(ValueError):
    """A failed audit with independently verified counters safe to include in the report."""

    def __init__(self, evidence):
        super().__init__("Unresolved usage")
        self.evidence = evidence


def audit(rows, records, required_rollouts):
    # A lost reply has an assigned rollout ID, but no capture. Never drop its receipt.
    observed = [r for r in rows if r.get("_nhx_startup_probe") or r.get("_nhx_model_calls")]
    missing = {r.get("_ng_rollout_id") for r in rows} - {r.get("_ng_rollout_id") for r in observed}
    if any(item["request_id"].partition("-")[0] in missing for item in records):
        raise ValueError("Delivery for a rollout without capture evidence")
    if not observed:
        raise ValueError("No live collection evidence")
    rows = observed
    startup = rows[0]["_nhx_startup_probe"]
    if (
        startup.get("stage") != "startup"
        or type(startup.get("tokens")) is not int
        or startup["tokens"] <= 0
        or not startup.get("request_id")
        or any(r.get("_nhx_startup_probe") != startup for r in rows)
    ):
        raise ValueError("Inconsistent host probes")
    evidence = usage(rows, records, required_rollouts=required_rollouts) | {"startup_tokens": startup["tokens"]}
    if evidence["unresolved"]:
        raise UnresolvedUsage(evidence)
    return evidence
