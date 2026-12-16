# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Public embedded PDP API backed by versioned Cedar policy and entity snapshots."""

import copy
import threading
from functools import lru_cache
from typing import Any

from cedarpy import PolicySet
from nhx.core.auth.app.embedded_pdp.cedar_engine import Evaluation, PolicyEngineError, load_policies
from nhx.core.auth.app.embedded_pdp.cedar_request import SERVICE_ID, MalformedInput, strings
from nhx.core.auth.app.embedded_pdp.cedar_snapshot import Snapshot, ref, uid
from nhx.core.auth.app.scope_families import with_scope_families

ENTRYPOINT_MAP = {"allow": 0, "has_permissions": 1, "has_role": 2}
# Limits the number of Cedar subrequests, not native CPU instructions or process memory.
MAX_CHECKS_PER_DECISION = 65_536


@lru_cache(maxsize=1)
def _default_policies() -> PolicySet:
    return load_policies()


class CedarPolicy:
    """Thread-confined evaluator over shared immutable Cedar handles."""

    def __init__(self, *, policies: PolicySet | None = None):
        self._owner_thread_id = threading.get_ident()
        self._policies = policies if policies is not None else _default_policies()
        self._snapshot: Snapshot | None = None

    def _assert_owner_thread(self) -> None:
        if self._owner_thread_id != threading.get_ident():
            raise RuntimeError("CedarPolicy used from a different thread")

    def set_data(self, data: dict[str, Any]) -> None:
        self._assert_owner_thread()
        self._snapshot = Snapshot(with_scope_families(copy.deepcopy(data)))

    def _current(self) -> tuple[Snapshot | None, PolicySet]:
        return self._snapshot, self._policies

    def decision(self, entrypoint: str, data: dict[str, Any]) -> dict[str, Any]:
        self._assert_owner_thread()
        snapshot, policies = self._current()
        if snapshot is None:
            raise PolicyEngineError("Policy data not loaded — refusing to evaluate (fail-closed)")
        allowed = False
        batch = entrypoint == "has_permissions" and "workspaces" in data
        try:
            ev = Evaluation(snapshot, policies, data, MAX_CHECKS_PER_DECISION)
            if entrypoint == "allow":
                allowed = ev.route()
            elif entrypoint == "has_role":
                allowed = ev.role()
            elif entrypoint == "has_permissions":
                if batch:
                    workspaces = strings(data["workspaces"])
                    votes = ev.permissions(workspaces)
                    return {"allowed_workspaces": [w for w, ok in zip(workspaces, votes, strict=True) if ok]}
                if isinstance(data.get("workspace"), str):
                    allowed = ev.permissions([data["workspace"]])[0]
            else:
                raise PolicyEngineError(f"Invalid entrypoint: {entrypoint}")
        except MalformedInput:
            if batch:
                return {"allowed_workspaces": []}
        if entrypoint == "allow":
            return {"allowed": allowed, "headers": {"X-NHX-Authorized": str(allowed).lower()}}
        return {"has_role" if entrypoint == "has_role" else "allowed": allowed}

    def evaluate(self, input_data: dict[str, Any], entrypoint: int = 0) -> list[dict[str, Any]]:
        """Legacy numeric entrypoint/result envelope used by direct PDP consumers."""
        if entrypoint not in ENTRYPOINT_MAP.values():
            raise PolicyEngineError(f"Invalid entrypoint: {entrypoint}")
        return [{"result": self.decision(tuple(ENTRYPOINT_MAP)[entrypoint], input_data)}]


class _PublishedPolicy(CedarPolicy):
    """A retained handle must see revocations and reloads before its next decision."""

    def _current(self) -> tuple[Snapshot | None, PolicySet]:
        manager = _policy_runtime
        with manager.lock:
            return manager.snapshot, manager.policies if manager.policies is not None else self._policies

    def set_data(self, data: dict[str, Any]) -> None:
        self._assert_owner_thread()
        raise PolicyEngineError(
            "Use set_policy_data to update the published runtime, or construct a standalone CedarPolicy"
        )


class _PolicyRuntimeManager:
    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.local = threading.local()
        self.data: dict[str, Any] | None = None
        self.snapshot: Snapshot | None = None
        self.policies: PolicySet | None = None
        self.version = 0
        self.generation = 0

    def publish(self, data: dict[str, Any], expected: int | None = None) -> bool:
        document = with_scope_families(copy.deepcopy(data))
        snapshot = Snapshot(document)
        with self.lock:
            if expected is not None and (self.data is None or expected != self.version):
                return False
            self.data, self.snapshot = document, snapshot
            self.version += 1
        return True

    def get_policy(self) -> CedarPolicy:
        with self.lock:
            if self.policies is None:
                self.policies = _default_policies()
            if getattr(self.local, "generation", None) != self.generation:
                self.local.policy = _PublishedPolicy(policies=self.policies)
                self.local.generation = self.generation
            policy: CedarPolicy = self.local.policy
            return policy


_policy_runtime = _PolicyRuntimeManager()


def get_policy() -> CedarPolicy:
    return _policy_runtime.get_policy()


def classify_workspace_grants(document: dict[str, Any], workspace: str, caller: str) -> bool:
    """Evaluate the administrative boundary against fresh facts, not the serving snapshot."""
    snapshot = Snapshot(document)
    # The workspace boundary compares direct grantees, not inherited permissions
    # or service defaults. Preserve the literal wildcard in the non-service set.
    non_service = [
        ref("Identity", identity)
        for identity, record in document["authz"]["principals"].items()
        if record.get("workspaces", {}).get(workspace) and SERVICE_ID.fullmatch(identity) is None
    ]
    _, policies = get_policy()._current()
    evaluator = Evaluation(snapshot, policies, {}, MAX_CHECKS_PER_DECISION)
    return evaluator.batch(
        [
            {
                "principal": uid("Identity", caller),
                "action": uid("Action", "inspectWorkspaceGrantBoundary"),
                "resource": uid("Workspace", workspace),
                "context": {"nonServiceGrantees": non_service},
            }
        ]
    )[0]


def set_policy_data(data: dict[str, Any]) -> None:
    _policy_runtime.publish(data)


def get_published_policy_data() -> tuple[dict[str, Any], int] | None:
    with _policy_runtime.lock:
        document, version = _policy_runtime.data, _policy_runtime.version
    # Public callers may mutate this JSON. Never share it with the route index.
    return (copy.deepcopy(document), version) if document is not None else None


def get_published_policy_version() -> int:
    with _policy_runtime.lock:
        return _policy_runtime.version if _policy_runtime.data is not None else 0


def set_policy_data_if_version(data: dict[str, Any], expected_version: int) -> bool:
    return _policy_runtime.publish(data, expected_version)


def has_policy_data() -> bool:
    return get_published_policy_version() != 0


def reload_policy() -> None:
    policies = load_policies()
    with _policy_runtime.lock:
        _policy_runtime.policies = policies
        _policy_runtime.generation += 1


def _reset_policy_state_for_testing() -> None:
    with _policy_runtime.lock:
        _policy_runtime.data = _policy_runtime.snapshot = _policy_runtime.policies = None
        _policy_runtime.version += 1
        _policy_runtime.generation += 1


def evaluate(entrypoint: str, input_data: dict[str, Any]) -> dict[str, Any]:
    if not validate_entrypoint(entrypoint):
        raise PolicyEngineError(f"Invalid entrypoint: {entrypoint}. Valid: {get_valid_entrypoints()}")
    try:
        return get_policy().decision(entrypoint, input_data)
    except PolicyEngineError:
        raise
    except Exception as exc:
        raise PolicyEngineError(f"Cedar evaluation failed: {exc}") from exc


def validate_entrypoint(entrypoint: str) -> bool:
    return entrypoint in ENTRYPOINT_MAP


def get_valid_entrypoints() -> list[str]:
    return list(ENTRYPOINT_MAP)
