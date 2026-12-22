# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Opt-in, process-local Go OPA. Evaluate only the application's fixed Rego documents."""

import copy
import threading
from importlib import import_module
from importlib.metadata import version
from pathlib import Path
from typing import Any, Protocol, Self

from nemo_helix_plugin.authz_format import validate_static_authz_data
from nhx.core.auth.app.embedded_pdp.contract import ENTRYPOINT_MAP, PolicyEngineError
from nhx.core.auth.app.scope_families import with_scope_families

POLICIES = Path(__file__).resolve().parents[1] / "policies"


class _Engine(Protocol):
    def add_policy(self, path: str, source: str) -> None: ...
    def add_data(self, value: dict) -> None: ...
    def eval_document(self, path: str, input: dict) -> Any: ...
    def close(self) -> None: ...


def _sources() -> dict[str, str]:
    sources = {p.name: p.read_text(encoding="utf-8") for p in sorted(POLICIES.glob("*.rego"))}
    required = {
        "authz.rego",
        "common.rego",
        "scopes.rego",
        "extract.rego",
        "authz_has_permissions.rego",
        "authz_has_role.rego",
    }
    if missing := required - sources.keys():
        raise PolicyEngineError(f"Missing packaged Rego modules: {sorted(missing)}")
    return sources


def _decision(engine: _Engine, entry: str, request: dict) -> dict:
    result = engine.eval_document(f"authz.{entry}", request)
    if isinstance(result, dict):
        if entry == "has_permissions" and "workspaces" in request:
            allowed = result.get("allowed_workspaces")
            if isinstance(allowed, list) and all(isinstance(ws, str) for ws in allowed):
                return result
        elif isinstance(result.get("has_role" if entry == "has_role" else "allowed"), bool):
            return result
    raise PolicyEngineError(f"Invalid Go OPA result for {entry}")


def _prepare(sources: dict[str, str], document: dict | None) -> _Engine:
    try:
        if version("opa-golib-python-bindings") != "0.5.0":
            raise PolicyEngineError("Go OPA requires opa-golib-python-bindings==0.5.0")
        engine: _Engine = import_module("opa_bindings").OpaEngine()
    except (ImportError, OSError) as exc:
        raise PolicyEngineError(
            "Go OPA unavailable: install opa-golib-python-bindings==0.5.0 on a supported platform"
        ) from exc
    try:
        for name, text in sources.items():
            engine.add_policy(name, text)
        engine.add_data(document if document is not None else {"authz": {}})
        # Adding modules does not compile every query. Never publish an engine
        # with missing/undefined entrypoints or compilation errors.
        for entry in ENTRYPOINT_MAP:
            _decision(engine, entry, {})
    except Exception as exc:
        engine.close()
        raise PolicyEngineError("Go OPA policy preparation failed") from exc
    return engine


class GoPolicyRuntime:
    """Publish whole engines, never add new data to a serving (merge-only) store.

    Writers serialize and prepare without blocking current readers. The binding
    serializes evaluation per engine; the reader lock fences native close so
    publication cannot retire a handle underneath an in-flight ctypes call.
    Metadata/version reads do not wait for native evaluation.
    """

    def __init__(self) -> None:
        self._writer = threading.Lock()
        self._state = threading.Lock()
        self._reader = threading.Lock()
        self._engine: _Engine | None = None
        self._document: dict | None = None
        self._sources: dict[str, str] | None = None
        self._version = 0

    def _swap(self, engine: _Engine, sources: dict[str, str], document: dict | None, *, published: bool) -> None:
        with self._reader, self._state:
            previous = self._engine
            self._engine, self._sources, self._document = engine, sources, document
            if published:
                self._version += 1
        if previous is not None:
            previous.close()

    def get_policy(self) -> Self:
        with self._state:
            if self._engine is not None:
                return self
        with self._writer:
            if self._engine is None:
                sources = _sources()
                self._swap(_prepare(sources, None), sources, None, published=False)
        return self

    def _publish(self, data: dict, expected_version: int | None) -> bool:
        with self._writer:
            if expected_version is not None and (self._document is None or self._version != expected_version):
                return False
            document = with_scope_families(copy.deepcopy(data))
            validate_static_authz_data(document)
            sources = self._sources or _sources()
            self._swap(_prepare(sources, document), sources, document, published=True)
            return True

    def set_data(self, data: dict) -> None:
        self._publish(data, None)

    def set_data_if_version(self, data: dict, expected_version: int) -> bool:
        return self._publish(data, expected_version)

    def published_data(self) -> tuple[dict, int] | None:
        with self._state:
            document, version = self._document, self._version
        return (copy.deepcopy(document), version) if document is not None else None

    def published_version(self) -> int:
        with self._state:
            return self._version if self._document is not None else 0

    def has_data(self) -> bool:
        return self.published_version() != 0

    def reload(self) -> None:
        with self._writer:
            sources = _sources()
            self._swap(_prepare(sources, self._document), sources, self._document, published=False)

    def evaluate(self, input_data: dict, entrypoint: int = 0) -> list[dict]:
        if entrypoint not in ENTRYPOINT_MAP.values():
            raise PolicyEngineError(f"Invalid entrypoint: {entrypoint}")
        name = tuple(ENTRYPOINT_MAP)[entrypoint]
        with self._reader:
            if self._document is None or self._engine is None:
                raise PolicyEngineError("Policy data not loaded — refusing to evaluate (fail-closed)")
            try:
                result = _decision(self._engine, name, input_data)
            except PolicyEngineError:
                raise
            except Exception as exc:
                raise PolicyEngineError(f"Go OPA evaluation failed for {name}") from exc
        return [{"result": result}]

    def close(self) -> None:
        """Retire the serving generation after the refresh loop has stopped."""
        with self._writer, self._reader, self._state:
            if self._engine is not None:
                self._engine.close()
            self._engine = self._document = self._sources = None
            self._version += 1
