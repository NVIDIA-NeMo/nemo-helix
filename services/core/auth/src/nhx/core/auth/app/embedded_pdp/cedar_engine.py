# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Cedar authorization stages. Evidence is always kept separate per identity and authority."""

import re
from collections.abc import Callable, Hashable, Iterable
from itertools import batched
from typing import Any, NamedTuple

from cedarpy import PolicySet, is_authorized_batch, validate_policies
from nhx.core.auth.app.embedded_pdp.cedar_request import SERVICE_ID, Claims, MalformedInput, string, strings
from nhx.core.auth.app.embedded_pdp.cedar_snapshot import ASSETS, Snapshot, ref, schema, uid
from nhx.core.auth.app.scope_families import scope_family


class PolicyEngineError(Exception):
    """Policy data or policy evaluation failure; no positive decision is available."""


def load_policies() -> PolicySet:
    text = "\n".join((ASSETS / f).read_text() for f in ("identity.cedar", "routes.cedar"))
    validation = validate_policies(text, schema())
    if not validation.validation_passed:
        raise PolicyEngineError(f"Invalid Cedar policies: {validation.errors}")
    return PolicySet.from_str(text)


def request(action: str, identity: str, context: dict[str, Any], binding: str = "empty") -> dict[str, Any]:
    return {
        "action": uid("Action", action),
        "principal": uid("Identity", identity),
        "resource": uid("Binding", binding),
        "context": context,
    }


def entity_path(base: str, workspace: str) -> str:
    prefix = f"/apis/entities/v2/workspaces/{workspace}/entities/"
    if base.startswith(prefix):
        match base[len(prefix) :].split("/"):
            case ["task_revision"]:
                return "revisionList"
            case ["task", name] if name:
                return "taskItem"
            case ["task_image_build", name] if name:
                return "buildItem"
            case ["task_image_build", "by-id", name] if name:
                return "buildById"
    return ""


def path_facts(base: str, prefix_lengths: tuple[int, ...]) -> dict[str, Any]:
    parts = base.split("/")
    segments = list(filter(None, parts))
    route = ""
    match segments:
        case ["apis", "entities", "v2", "workspaces"]:
            route = "workspaceCollection"
        case ["apis", "entities", "v2", "workspaces", _]:
            route = "workspace"
        case ["apis", "entities", "v2", "workspaces", _, _, *_]:
            route = "workspaceSubresource"
        case ["apis", "entities", "v2", "workspace-deletions", _]:
            route = "workspaceDeletion"
    # Project only lengths that occur in this configuration. Copying every
    # prefix of a slash-heavy path costs quadratic space even with no fences.
    prefixes = [base[:n] for n in prefix_lengths if n == len(base) or (n < len(base) and base[n] == "/")]
    return {
        "pathPrefixes": prefixes,
        "entitiesNamespace": base.startswith("/apis/entities/v2/"),
        "entityRoute": route,
        "entityWorkspace": segments[4] if len(segments) > 4 else "",
        "subresource": segments[5] if len(segments) > 5 else "",
        "secretValuePath": len(parts) == 9
        and parts[4] == "workspaces"
        and parts[6] == "secrets"
        and parts[8] == "access",
    }


class Candidate(NamedTuple):
    identity: str
    actor_side: bool
    required: tuple[str, ...]
    explicit_group: bool = False


def distinct_inputs[T: Hashable](inputs: Iterable[T]) -> tuple[list[T], list[int]]:
    """Request-local interning with a scatter index preserving order and multiplicity."""
    indices: dict[T, int] = {}
    positions = [indices.setdefault(key, len(indices)) for key in inputs]
    return list(indices), positions


class Evaluation:
    """One external decision, one immutable generation, one shared fan-out budget."""

    def __init__(self, snapshot: Snapshot, policies: PolicySet, data: dict[str, Any], max_checks: int):
        self.snapshot = snapshot
        self.policies = policies
        self.data = data
        self.claims = Claims(data)
        self.remaining = max_checks

    def check_budget(self, count: int) -> None:
        if count > self.remaining:
            raise PolicyEngineError("Cedar request exceeds the authorization check budget")

    def batch(self, requests: Iterable[dict[str, Any]]) -> list[bool]:
        results = []
        for chunk in batched(requests, 128):
            self.check_budget(len(chunk))
            self.remaining -= len(chunk)
            decisions = is_authorized_batch(list(chunk), self.policies, self.snapshot.entities, schema=schema())
            if len(decisions) != len(chunk):
                raise PolicyEngineError("Incomplete Cedar evaluation batch")
            for d in decisions:
                if d.diagnostics.errors:
                    raise PolicyEngineError(f"Cedar evaluation diagnostics: {d.diagnostics.errors}")
                results.append(d.allowed)
        return results

    def _distinct_batch[T: Hashable](self, inputs: Iterable[T], build: Callable[[T], dict[str, Any]]) -> list[bool]:
        unique, positions = distinct_inputs(inputs)
        results = self.batch(build(key) for key in unique)
        return [results[i] for i in positions]

    def decide(self, action: str, context: dict[str, Any]) -> bool:
        return self.batch([request(action, self.claims.id, context)])[0]

    def _candidates(self, required: list[str], actor_side: bool) -> list[Candidate]:
        ids = self.claims.actors if actor_side else self.claims.subjects
        perms = tuple(sorted(set(required)))
        return [Candidate(i, actor_side, perms) for i in ids]

    def _bindings(self, workspace: str, candidates: list[Candidate]) -> tuple[str, ...]:
        # These are the ONLY workspace-varying inputs to the three stages below.
        # Keep the wildcard binding separate from each concrete identity's binding.
        binding = self.snapshot.binding
        return (binding("*", workspace), *(binding(c.identity, workspace) for c in candidates))

    def _permission_request(self, candidate: Candidate, permission: str, bound: str, public: str) -> dict[str, Any]:
        if candidate.explicit_group:
            return request("groupPermission", candidate.identity, {"permission": permission}, bound)
        ws, slash, name = permission.partition("/")
        if slash:
            # A qualified requirement uses its *own*, fixed workspace regardless of the row.
            bound = self.snapshot.binding(candidate.identity, ws)
            public = self.snapshot.binding("*", ws)
        c = self.claims
        return request(
            "permission",
            candidate.identity,
            {
                "wellFormed": "/" not in name,
                "qualified": bool(slash),
                "permission": name if slash else permission,
                "public": ref("Binding", public),
                "actor": ref("Identity", c.id),
                "callerKind": c.kind,
                "serviceId": bool(SERVICE_ID.fullmatch(candidate.identity)),
                "actorSide": candidate.actor_side,
                "delegated": bool(c.obo),
            },
            bound,
        )

    def _coverage(self, rows: list[tuple[str, ...]], candidates: list[Candidate]) -> list[bool]:
        # All three stages share row-major order; within each row each candidate
        # retains its own evidence. Never combine permissions obtained by aliases.
        self.check_budget(len(rows) * sum(len(c.required) + 1 for c in candidates))
        grants = iter(
            self.batch(
                self._permission_request(c, p, row[index], row[0])
                for row in rows
                for index, c in enumerate(candidates, 1)
                for p in c.required
            )
        )
        return self._distinct_batch(
            ((c, tuple(p for p in c.required if next(grants))) for _ in rows for c in candidates),
            lambda key: request("covers", key[0].identity, {"required": key[0].required, "granted": key[1]}),
        )

    def witnesses(
        self, workspace: str, required: list[str], actor_side: bool, *, direct_wildcard_read: bool = False
    ) -> list[str]:
        candidates = self._candidates(required, actor_side)
        if direct_wildcard_read:
            workspace = "system"
            # The actor's own service ID retains its normal service semantics, even
            # when it also appears in groups. Other service-shaped groups use only
            # their explicit bindings for this route check (not service defaults).
            groups = {g for g in self.claims.actor_groups if g != self.claims.id and SERVICE_ID.fullmatch(g)}
            candidates = [c._replace(explicit_group=c.identity in groups) for c in candidates]
        votes = self._coverage([self._bindings(workspace, candidates)], candidates)
        return [c.identity for c, allowed in zip(candidates, votes, strict=True) if allowed]

    def permissions(self, workspaces: list[str]) -> list[bool]:
        c, d = self.claims, self.data
        explicit = "actor_permissions" in d or "subject_permissions" in d
        ak = "actor_permissions" if explicit else "permissions"
        sk = "subject_permissions" if explicit else "permissions"
        check_a = ak in d if explicit else not c.obo
        check_s = sk in d if explicit else bool(c.obo)
        actors = self._candidates(strings(d.get(ak)), True) if check_a else []
        subjects = self._candidates(strings(d.get(sk)), False) if check_s else []
        candidates = actors + subjects
        # Charge the logical fan-out, even for repeated workspaces and rows.
        self.check_budget(len(workspaces) * (1 + sum(len(c.required) + 1 for c in candidates)))
        # Intern equal inputs, not decisions. Rows contain the whole binding
        # vector; selectors, authority sides, and the snapshot are request-local
        # constants. The evaluator below never receives a workspace name.
        rows, positions = distinct_inputs(self._bindings(ws, candidates) for ws in workspaces)
        votes = iter(self._coverage(rows, candidates))
        results = self._distinct_batch(
            (
                (tuple(a.identity for a in actors if next(votes)), tuple(s.identity for s in subjects if next(votes)))
                for _ in rows
            ),
            lambda key: request(
                "query",
                c.id,
                {
                    "explicit": explicit,
                    "actors": c.actors,
                    "checkActor": check_a,
                    "checkSubject": check_s,
                    "actorWitnesses": key[0],
                    "subjectWitnesses": key[1],
                },
            ),
        )
        return [results[index] for index in positions]

    def role(self) -> bool:
        ws, role = string(self.data.get("workspace")), string(self.data.get("role"))
        ids = self.claims.role_ids
        self.check_budget(len(ids) + 1)
        results = self.batch(
            request("role", i, {"role": role, "serviceId": bool(SERVICE_ID.fullmatch(i))}, self.snapshot.binding(i, ws))
            for i in ids
        )
        return self.decide("membership", {"witnesses": [i for i, result in zip(ids, results, strict=True) if result]})

    def route(self) -> bool:
        c, d, s = self.claims, self.data, self.snapshot
        pattern, ws, op = s.routes.match(c.path, c.method)
        branch = op.get("delegated" if c.obo else "direct")
        contract = branch or {}
        actor_perms, subject_perms = contract.get("actor_perms", []), contract.get("subject_perms", [])
        workspace = ws or "system"
        base = c.path.partition("?")[0]
        target = d.get("target", {})
        if not isinstance(target, dict):
            raise MalformedInput("target must be a record")
        ctx = {
            "verified": d.get("verified_workload_delegation") is True,
            "delegated": bool(c.obo),
            "serviceId": c.service_id,
            "methodLower": c.method.lower(),
            "pattern": pattern,
            "actorCount": len(actor_perms),
            "actorPerms": actor_perms,
            "subjectCount": len(subject_perms),
            "subjectPerms": subject_perms,
        }
        secret = self.decide("secretDelegation", ctx)
        ep = entity_path(base, workspace)
        ctx.update(
            {
                "secretDelegation": secret,
                "workspace": workspace,
                "workloadWorkspace": string(d.get("nhx_workload_workspace", "")),
                "imageBuildJob": bool(
                    re.fullmatch(r"task-image-build-[a-f0-9]{16}-[0-9]+", string(d.get("nhx_workload_job", "")))
                ),
                "serviceAccount": bool(
                    re.fullmatch(r"system:serviceaccount:[a-z0-9][-a-z0-9]*:[a-z0-9][-a-z0-9.]*", c.id)
                ),
                "actorBinding": ref("Binding", s.binding(c.id, workspace)),
                "method": c.method,
                "entityPath": ep,
                "actorWitnesses": self.witnesses(
                    workspace,
                    actor_perms,
                    True,
                    direct_wildcard_read=ws == "-" and c.method in {"GET", "HEAD"} and not c.obo,
                ),
                "checkSubject": "subject_perms" in contract,
                "subjectWitnesses": self.witnesses(workspace, subject_perms, False)
                if "subject_perms" in contract
                else [],
                "buildWitnesses": self.witnesses(
                    workspace, ["evaluator.tasks.read", "evaluator.tasks.image-builds.create"], False
                )
                if ep
                else [],
            }
        )
        grant = self.decide("contractGrant", ctx)
        ctx.update(path_facts(base, s.prefix_lengths))
        ctx.update(
            {
                "contractGrant": grant,
                "path": c.path,
                "callerKind": c.kind,
                "actors": [ref("Identity", i) for i in c.actors],
                "subjects": [ref("Identity", i) for i in c.subjects],
                "actorServices": [i for i in c.actors if SERVICE_ID.fullmatch(i)],
                "subjectServices": [i for i in c.subjects if SERVICE_ID.fullmatch(i)],
                "hasBranch": branch is not None,
                "hasEndpoints": bool(s.routes.endpoints),
                "deny": op.get("deny") is True,
                "restrictedOnly": op.get("restricted_services_only", False),
                "allowedServices": [ref("Identity", i) for i in op.get("allowed_restricted_services", [])],
                "requiredScopes": strings(op.get("scopes", [])),
                "scopes": c.scopes,
                "families": [f for scope in c.scopes if (f := scope_family(scope))],
                "requireScope": d.get("require_api_scope", False) is not False,
                "callers": strings(op.get("callers", [])),
                "targetService": string(target.get("service", "")),
                "targetType": string(target.get("entity_type", "")),
            }
        )
        return self.decide("route", ctx)
