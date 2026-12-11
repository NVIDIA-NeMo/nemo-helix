# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Authorization derivation for the evals plugin (every route ruled, no problems)."""

from __future__ import annotations

from nemo_evals.service import EvaluatorPluginService
from nemo_helix_plugin.authz import CallerKind
from nemo_helix_plugin.authz_discovery import _derive_service_contribution


def test_evaluator_authz_derivation_has_no_problems() -> None:
    contrib, problems, _warnings = _derive_service_contribution(EvaluatorPluginService())
    assert problems == []
    # A route-level description must match the one the job factory stamps on the same permission.
    assert [w for w in _warnings if "conflicting descriptions" in w] == []

    # Job-factory perms plus the hand-written hello read perm, all declared.
    assert {
        "evaluator.create",
        "evaluator.list",
        "evaluator.read",
        "evaluator.delete",
        "evaluator.cancel",
        "evaluator.hello.read",
    } <= set(contrib.permissions)

    # Pin the two hand-written routes (mirrors the garak test's healthz spot-check).
    assert contrib.endpoints["/apis/evals/v1/healthz"]["get"].permissions == []
    assert contrib.endpoints["/apis/evals/v1/hello/{name}"]["get"].permissions == ["evaluator.hello.read"]

    # Pin the job-collection verb->permission mapping so a mis-stamp (e.g. create<->read) is
    # localized to this plugin, not only caught by the central factory test.
    jobs = "/apis/evals/v2/workspaces/{workspace}/evaluate/jobs"
    assert contrib.endpoints[jobs]["post"].permissions == ["evaluator.create"]
    assert contrib.endpoints[jobs]["get"].permissions == ["evaluator.list"]
    assert contrib.endpoints[f"{jobs}/{{name}}"]["delete"].permissions == ["evaluator.delete"]

    runs = "/apis/evals/v2/workspaces/{workspace}/agent-evaluate/runs"
    binding = contrib.endpoints[runs]["post"]
    assert binding.permissions == ["evaluator.taskset-runs.create"]
    assert binding.callers == [CallerKind.PRINCIPAL]
    assert binding.scopes == ["evaluator:write", "platform:write"]

    for path, permission in [
        (runs, "list"),
        (f"{runs}/{{run_id}}", "read"),
        (f"{runs}/{{run_id}}/tasks", "read"),
        (f"{runs}/{{run_id}}/tasks/{{task_index}}", "read"),
    ]:
        binding = contrib.endpoints[path]["get"]
        assert binding.permissions == [f"evaluator.taskset-runs.{permission}"]
        assert binding.callers == [CallerKind.PRINCIPAL]
        assert binding.scopes == ["evaluator:read", "platform:read"]

    binding = contrib.endpoints["/apis/evals/v2/workspaces/{workspace}/agent-evaluate/sandbox-profiles"]["get"]
    assert binding.permissions == ["evaluator.sandbox-profiles.list"]
    assert binding.callers == [CallerKind.PRINCIPAL]
    assert binding.scopes == ["evaluator:read", "platform:read"]

    profiles = "/apis/evals/v2/workspaces/{workspace}/agent-evaluate/sandbox-profiles"
    binding = contrib.endpoints[f"{profiles}/{{profile}}/network"]["get"]
    assert binding.permissions == ["evaluator.sandbox-profiles.read"]
    assert binding.callers == [CallerKind.PRINCIPAL]
    assert binding.scopes == ["evaluator:read", "platform:read"]

    # No route requires the restricted-profile permission: submit checks it in the handler. It is declared
    # through the role grants, to Admin and to the plugin's own role, and to no other role.
    assert contrib.permissions["evaluator.sandbox-profiles.restricted.admin"]
    assert contrib.role_permissions == {
        "Admin": ["evaluator.sandbox-profiles.restricted.admin"],
        "EvalsRestrictedSandbox": ["evaluator.sandbox-profiles.restricted.admin"],
    }
    for methods in contrib.endpoints.values():
        for binding in methods.values():
            assert "evaluator.sandbox-profiles.restricted.admin" not in binding.permissions

    # Every mounted route carries a valid rule (none falls through to deny).
    assert contrib.endpoints
    for methods in contrib.endpoints.values():
        for binding in methods.values():
            assert binding.deny is False
