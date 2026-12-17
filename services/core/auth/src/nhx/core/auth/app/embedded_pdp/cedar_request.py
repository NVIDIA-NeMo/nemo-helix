# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Translate direct and Envoy input into the same identity and routing facts."""

import re
from dataclasses import dataclass
from typing import Any

SERVICE_ID = re.compile(r"service:[a-zA-Z0-9][a-zA-Z0-9_.-]{0,127}")
HF = "/apis/files/v2/hf/api/models/"
HF_FALLBACK = HF + "{path:path}"


class MalformedInput(ValueError):
    """An expected input claim had the wrong shape."""


def string(value: Any) -> str:
    if not isinstance(value, str):
        raise MalformedInput("Expected a string in authorization input")
    return value


def strings(values: Any) -> list[str]:
    if not isinstance(values, list):
        raise MalformedInput("Expected a string array in authorization input")
    return [string(s) for s in values]


def record(parent: dict[str, Any], key: str) -> dict[str, Any]:
    value = parent.get(key, {})
    if not isinstance(value, dict):
        raise MalformedInput(f"Expected a record for {key}")
    return value


class Claims:
    def __init__(self, data: dict[str, Any]):
        http = record(record(record(data, "attributes"), "request"), "http")
        headers: dict[str, str] = {}
        for key, value in record(http, "headers").items():
            name = string(key).lower()
            if name in headers and headers[name] != value:
                raise MalformedInput("Conflicting values for a case-insensitive header")
            headers[name] = string(value)
        has_id = "principal_id" in data or "x-nhx-principal-id" in headers

        def field(key: str, header: str) -> str:
            return string(data.get(key, headers.get("x-nhx-" + header, "")))

        def array(key: str, header: str, sep: str = ",") -> list[str]:
            return strings(data[key]) if key in data else headers.get("x-nhx-" + header, "").split(sep)

        self.id = field("principal_id", "principal-id")
        self.obo = field("on_behalf_of_principal_id", "principal-on-behalf-of")
        prefix = "principal-on-behalf-of-" if self.obo else "principal-"
        email = field("principal_email", prefix + "email")
        groups = array("principal_groups", prefix + "groups")
        actor_account = field("actor_account_id", "actor-account-id")
        actor_aliases = array("actor_aliases", "actor-aliases")
        subject_account = field("subject_account_id", "subject-account-id")
        subject_aliases = array("subject_aliases", "subject-aliases")
        actor_email = string(data.get("actor_email", headers.get("x-nhx-principal-email", "") if self.obo else email))
        actor_groups = array("actor_groups", "principal-groups") if self.obo or "actor_groups" in data else groups
        self.actor_groups = actor_groups
        self.actors = (
            sorted({self.id, actor_account, actor_email, *actor_aliases, *actor_groups} - {"", "*"}) if self.id else []
        )
        self.subjects = (
            sorted({self.obo, subject_account, email, *subject_aliases, *groups} - {"", "*"}) if self.obo else []
        )
        aliases = set(actor_aliases + subject_aliases) - {"*"}
        self.role_ids = (
            sorted({self.id, actor_account, email, *groups, self.obo, subject_account, *aliases} - {""})
            if has_id
            else []
        )
        self.service_id = bool(SERVICE_ID.fullmatch(self.id))
        self.kind = string(data.get("caller_kind", "")) or ("service_principal" if self.service_id else "principal")
        self.method = string(data.get("method", http.get("method", "")))
        self.path = string(data.get("path", http.get("path", "")))
        self.scopes = array("scopes", "scopes", " ")


@dataclass(frozen=True)
class Pattern:
    path: str
    prefix: tuple[str, ...]
    rest: bool
    score: int
    ws_index: int | None

    @classmethod
    def compile(cls, path: str):
        parts = path.split("/")
        ws = next((i for i, p in enumerate(parts) if p in ("{workspace}", "{workspace_id}")), None)
        if ws is None:
            ws = next((i for i, p in enumerate(parts) if i and parts[i - 1] == "workspaces" and placeholder(p)), None)
        catch = path.endswith("/{path:path}") or (
            "/-/" in path
            and not path.startswith("/-/")
            and len(path.split("/-/", 1)[1].split("/")) == 1
            and placeholder(parts[-1])
        )
        return cls(path, tuple(parts[:-1] if catch else parts), catch, sum(p.startswith("{") for p in parts), ws)

    def matches(self, parts: list[str]) -> bool:
        if (len(parts) <= len(self.prefix)) if self.rest else (len(parts) != len(self.prefix)):
            return False
        return all(p == s or (bool(s) and placeholder(p)) for p, s in zip(self.prefix, parts, strict=False))


def placeholder(s: str) -> bool:
    return s.startswith("{") and s.endswith("}")


class Routes:
    def __init__(self, endpoints: dict[str, Any]):
        self.endpoints = endpoints
        self.patterns = sorted((Pattern.compile(p) for p in endpoints), key=lambda p: (p.score, p.path))

    def match(self, path: str, method: str) -> tuple[str, str, dict[str, Any]]:
        # Bound route splitting and contextual path allocations before creating either.
        if len(path) > 65_536:
            raise MalformedInput("Path exceeds 65536 characters")
        base = path.partition("?")[0]
        parts = base.split("/")
        candidates = [p for p in self.patterns if p.matches(parts)]
        if base.startswith(HF) or base == HF[:-1]:
            metadata = [p for p in candidates if p.path.startswith(HF) and p.path != HF_FALLBACK]
            candidates = metadata or [Pattern.compile(HF_FALLBACK)]
        if not candidates:
            return "", "", {}
        supported = [p for p in candidates if method.lower() in self.endpoints.get(p.path, {})]
        ranked = supported or candidates
        selected = ranked[0]
        if len(ranked) > 1 and ranked[1].score == selected.score:
            # A complete-rule conflict in the previous evaluator was not a grant.
            # Treat the path as known but without a selectable contract, including
            # when both declarations appear equivalent (workspace extraction and
            # exact matched pattern are also policy inputs).
            return selected.path, "", {}
        workspace = parts[selected.ws_index] if selected.ws_index is not None else ""
        return selected.path, workspace, self.endpoints.get(selected.path, {}).get(method.lower(), {})
