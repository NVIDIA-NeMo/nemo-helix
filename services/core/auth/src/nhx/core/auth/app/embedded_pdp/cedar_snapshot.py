# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Compile a policy-data generation into immutable Cedar entities and a route index."""

import json
from collections import defaultdict
from functools import lru_cache
from pathlib import Path
from typing import Any

from cedarpy import Entities, Schema
from nemo_helix_plugin.authz_format import validate_static_authz_data
from nhx.core.auth.app.embedded_pdp.cedar_request import Routes, strings

ASSETS = Path(__file__).resolve().parents[2] / "assets" / "cedar"


@lru_cache(maxsize=1)
def schema() -> Schema:
    return Schema.from_str((ASSETS / "authz.cedarschema").read_text())


def uid(kind: str, name: str) -> dict[str, str]:
    return {"type": kind, "id": name}


def ref(kind: str, name: str) -> dict[str, dict[str, str]]:
    return {"__entity": uid(kind, name)}


class Snapshot:
    def __init__(self, document: dict[str, Any]):
        validate_static_authz_data(document)
        auth = document.get("authz", {})
        roles = auth.get("roles", {})
        entries = []
        self.routes = Routes(auth.get("endpoints", {}))
        self.bindings: dict[tuple[str, str], str] = {}
        interned: dict[tuple[str, ...], str] = {}
        role_attrs = {}

        def entity(kind, name, attrs, tags=None):
            entries.append({"uid": uid(kind, name), "attrs": attrs, "parents": [], "tags": tags or {}})

        def inherited(name):
            if name not in role_attrs:
                chain = frontier = {name}
                for _ in range(4):
                    frontier = {r for n in frontier for r in strings(roles.get(n, {}).get("includes", []))} - chain
                    chain = chain | frontier
                normal, service = set(), set()
                for n in chain:
                    role = roles.get(n, {})
                    (service if role.get("service_only", False) else normal).update(
                        strings(role.get("permissions", []))
                    )
                role_attrs[name] = normal, service
            return role_attrs[name]

        def binding(names, key=None):
            names = tuple(sorted(set(names)))
            if names in interned and key is None:
                return interned[names]
            key = key or str(len(interned))
            ordinary, service = set(), set()
            for name in names:
                a, b = inherited(name)
                ordinary.update(a)
                service.update(b)
            entity(
                "Binding",
                key,
                {
                    "roles": list(names),
                    "ordinary": sorted(ordinary),
                    "service": sorted(service),
                    "all": sorted(ordinary | service),
                },
            )
            interned[names] = key
            return key

        binding([], "empty")
        binding(["ServiceSystem"], "service")
        binding(["DelegatedService"], "delegated")
        members = defaultdict(list)
        for identity, record in auth.get("principals", {}).items():
            for workspace, names in record.get("workspaces", {}).items():
                names = strings(names)
                self.bindings[identity, workspace] = binding(names)
                if workspace == "system":
                    for name in set(names):
                        members[name].append(ref("Identity", identity))
        members.setdefault("HelixAdmin", [])
        for role, identities in members.items():
            entity("Role", role, {"systemMembers": identities})
        for identity, name in auth.get("restricted_service_roles", {}).items():
            entity("Identity", identity, {"restricted": ref("Binding", binding([name]))})
        prefixes = strings(auth.get("config", {}).get("denied_plugin_prefixes", []))
        self.prefix_lengths = tuple(sorted({len(p) for p in prefixes}))
        entity(
            "Config",
            "platform",
            {
                "scopeFamilies": [f for f, v in auth.get("scope_families", {}).items() if v],
                "deniedPrefixes": prefixes,
            },
            {k: ref("Identity", v) for k, v in auth.get("entity_mutation_owners", {}).items()},
        )
        self.entities = Entities.from_json_str(json.dumps(entries), schema())

    def binding(self, identity: str, workspace: str) -> str:
        return self.bindings.get((identity, workspace), "empty")
