# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Runtime selection and policy data publication for the embedded PDP."""

import hashlib
import json
import logging
import threading
from functools import lru_cache
from importlib.util import find_spec
from pathlib import Path
from typing import Any, Dict, List, Literal, Optional, cast

from nemo_helix_plugin.authz_format import validate_static_authz_data
from nhx.core.auth.app.embedded_pdp.policy_wasm import ensure_embedded_policy_wasm
from nhx.core.auth.app.embedded_pdp.regorus import NATIVE_MODULE, RegorusPolicy, load_program
from nhx.core.auth.app.scope_families import with_scope_families
from wasmtime import Config, Engine, Func, FuncType, Instance, Limits, Memory, MemoryType, Module, Store, ValType

logger = logging.getLogger(__name__)

# Entrypoint IDs (order of -e flags in: opa build -e authz/allow -e authz/has_permissions -e authz/has_role)
ENTRYPOINT_MAP = {"allow": 0, "has_permissions": 1, "has_role": 2}

DATA_LOADING_FUEL = 10_000_000_000


class PolicyEngineError(Exception):
    """Error during policy evaluation."""


@lru_cache(maxsize=3)
def uses_regorus(mode: Literal["wasmtime", "regorus", "auto"]) -> bool:
    if mode == "wasmtime":
        return False
    if find_spec(NATIVE_MODULE) is not None:
        return True
    if mode == "regorus":
        raise PolicyEngineError("Regorus is unavailable. Use a release Auth image containing the Regorus extension.")
    logger.info("Regorus extension is absent. Using Wasmtime for embedded authorization.")
    return False


_engine_lock = threading.Lock()
_engine: Optional[Engine] = None


def _get_engine() -> Engine:
    """Return the process-wide wasmtime Engine.

    Engine setup is the heavyweight step in wasmtime — JIT code generation and process-wide
    trap/signal-handling registration — and wasmtime's own guidance is one Engine per process with
    many cheap Stores created from it. Creating a fresh Engine per thread-local OPAPolicy would
    churn through many Engines over an xdist worker's lifetime; that churn, not any single test, is
    what was crashing workers with no traceback ("node down: Not properly terminated").

    A lock makes it a true singleton: ``Engine()`` releases the GIL, so without one, threads that
    start at the same time can each build an Engine, and a module compiled with one Engine cannot
    be instantiated in a Store of another.
    """
    global _engine
    with _engine_lock:
        if _engine is None:
            config = Config()
            config.consume_fuel = True
            _engine = Engine(config)
        return _engine


_module_cache_lock = threading.Lock()
_module_cache: Dict[Path, tuple[Engine, bytes, Module]] = {}


def _load_module(engine: Engine, wasm_path: str) -> Module:
    """Return the policy module at ``wasm_path`` compiled for ``engine``, compiling it once per process.

    Compiling the OPA policy module costs about 0.3 CPU-s, and wasmtime spreads each compile across
    every core, so compiling per OPAPolicy (one per thread, and again after every reload) made
    concurrent callers contend for the CPU. A compiled Module is immutable and can be instantiated
    in any Store of the Engine that compiled it, so every OPAPolicy shares one.

    Entries are keyed by the file's content digest, not its mtime: OPA builds stamp policy.wasm
    with mtime 0, so rebuilding it through ``ensure_embedded_policy_wasm`` can keep both its mtime
    and its size. They also record the Engine, so a module is only reused with the Engine that
    compiled it.
    """
    path = Path(wasm_path).resolve()
    wasm = path.read_bytes()
    digest = hashlib.sha256(wasm).digest()
    with _module_cache_lock:
        cached = _module_cache.get(path)
        if cached is None or cached[0] is not engine or cached[1] != digest:
            cached = (engine, digest, Module(engine, wasm))
            _module_cache[path] = cached
        return cached[2]


class OPAPolicy:
    """Wrapper for OPA WASM policy evaluation."""

    def __init__(self, wasm_path: str, *, fuel_limit: int = 1_500_000_000, memory_limit_mb: int = 256):
        self._owner_thread_id = threading.get_ident()
        engine = _get_engine()

        self.fuel_limit = fuel_limit
        self.store = Store(engine)
        self.store.set_fuel(DATA_LOADING_FUEL)
        self.store.set_limits(memory_size=memory_limit_mb * 1024 * 1024)
        module = _load_module(engine, wasm_path)

        # OPA requires these imports (in order they appear in the module)
        # env::opa_builtin0..4, env::opa_abort, env::memory
        self.memory = Memory(self.store, MemoryType(Limits(16, memory_limit_mb * 16)))

        imports = [
            Func(self.store, FuncType([ValType.i32(), ValType.i32()], [ValType.i32()]), lambda a, b: 0),  # builtin0
            Func(
                self.store, FuncType([ValType.i32(), ValType.i32(), ValType.i32()], [ValType.i32()]), lambda a, b, c: 0
            ),  # builtin1
            Func(
                self.store,
                FuncType([ValType.i32(), ValType.i32(), ValType.i32(), ValType.i32()], [ValType.i32()]),
                lambda a, b, c, d: 0,
            ),  # builtin2
            Func(
                self.store,
                FuncType([ValType.i32(), ValType.i32(), ValType.i32(), ValType.i32(), ValType.i32()], [ValType.i32()]),
                lambda a, b, c, d, e: 0,
            ),  # builtin3
            Func(
                self.store,
                FuncType(
                    [ValType.i32(), ValType.i32(), ValType.i32(), ValType.i32(), ValType.i32(), ValType.i32()],
                    [ValType.i32()],
                ),
                lambda a, b, c, d, e, f: 0,
            ),  # builtin4
            Func(self.store, FuncType([ValType.i32()], []), lambda addr: None),  # opa_abort
            self.memory,
        ]

        self.instance = Instance(self.store, module, imports)
        self.exports = self.instance.exports(self.store)
        self._base_heap = self._export_func("opa_heap_ptr_get")(self.store)
        self._data_heap = self._base_heap
        self._data_addr: Optional[int] = None

    def _assert_owner_thread(self) -> None:
        current_thread_id = threading.get_ident()
        if current_thread_id != self._owner_thread_id:
            raise RuntimeError(
                f"OPAPolicy used from a different thread (owner={self._owner_thread_id}, current={current_thread_id})"
            )

    def _export_func(self, name: str) -> Func:
        self._assert_owner_thread()
        return cast(Func, self.exports[name])

    def _write_json(self, data: Any) -> int:
        """Write JSON to WASM memory, return OPA value address."""
        self._assert_owner_thread()
        json_bytes = json.dumps(data).encode("utf-8")
        addr = self._export_func("opa_malloc")(self.store, len(json_bytes))
        self.memory.write(self.store, json_bytes, addr)
        return self._export_func("opa_json_parse")(self.store, addr, len(json_bytes))

    def _read_json(self, addr: int) -> Any:
        """Read OPA value as JSON from WASM memory."""
        self._assert_owner_thread()
        json_addr = self._export_func("opa_json_dump")(self.store, addr)
        mem = self.memory.data_ptr(self.store)
        end = json_addr
        while mem[end] != 0:
            end += 1
        return json.loads(bytes(mem[json_addr:end]).decode("utf-8"))

    def set_data(self, data: Dict[str, Any]) -> None:
        """Set the base data document."""
        self._assert_owner_thread()
        validate_static_authz_data(data)
        self.store.set_fuel(DATA_LOADING_FUEL)
        self._export_func("opa_heap_ptr_set")(self.store, self._base_heap)
        data_addr = self._write_json(data)
        if not data_addr:
            raise PolicyEngineError("WASM rejected the authorization document")
        self._data_addr = data_addr
        self._data_heap = self._export_func("opa_heap_ptr_get")(self.store)

    def evaluate(self, input_data: Dict[str, Any], entrypoint: int = 0) -> Any:
        """Evaluate policy with given input."""
        self._assert_owner_thread()
        if self._data_addr is None:
            raise PolicyEngineError("Policy data not loaded — refusing to evaluate (fail-closed)")

        self.store.set_fuel(self.fuel_limit)

        heap_base = getattr(self, "_data_heap", self._base_heap)
        self._export_func("opa_heap_ptr_set")(self.store, heap_base)

        ctx = self._export_func("opa_eval_ctx_new")(self.store)
        self._export_func("opa_eval_ctx_set_input")(self.store, ctx, self._write_json(input_data))
        self._export_func("opa_eval_ctx_set_data")(self.store, ctx, self._data_addr)
        self._export_func("opa_eval_ctx_set_entrypoint")(self.store, ctx, entrypoint)

        self._export_func("eval")(self.store, ctx)
        return self._read_json(self._export_func("opa_eval_ctx_get_result")(self.store, ctx))

    def decision(self, entrypoint: str, input_data: dict[str, Any]) -> dict[str, Any] | None:
        try:
            result = self.evaluate(input_data, ENTRYPOINT_MAP[entrypoint])
        except PolicyEngineError:
            raise
        except Exception as exc:
            if "all fuel consumed" in str(exc):
                raise PolicyEngineError(f"Policy evaluation exceeded fuel limit for entrypoint '{entrypoint}'") from exc
            if "memory" in str(exc).lower():
                raise PolicyEngineError(
                    f"Policy evaluation exceeded memory limit for entrypoint '{entrypoint}'"
                ) from exc
            raise PolicyEngineError(f"WASM execution error: {exc}") from exc

        if isinstance(result, list):
            result = result[0] if result else None
        if isinstance(result, dict) and "result" in result:
            result = result["result"]
        if result is not None and not isinstance(result, dict):
            raise PolicyEngineError("WASM returned an invalid decision")
        return result


class _PolicyRuntimeManager:
    """Owns policy data snapshots and thread-local evaluator runtimes."""

    def __init__(self) -> None:
        self._local = threading.local()
        self._lock = threading.Lock()
        self._data: Dict[str, Any] = {}
        self._data_loaded = False
        self._data_version = 0
        self._generation = 0

    def _clear_thread_policy(self) -> None:
        for attr in ("policy", "policy_generation", "policy_data_version"):
            if hasattr(self._local, attr):
                delattr(self._local, attr)

    def _create_policy(self) -> OPAPolicy | RegorusPolicy:
        from nhx.common.config import get_service_config
        from nhx.core.auth.config import AuthServiceConfig

        cfg = get_service_config(AuthServiceConfig)
        if uses_regorus(cfg.embedded_pdp_backend):
            return RegorusPolicy(
                load_program(),
                time_limit_ms=cfg.embedded_pdp_regorus_timeout_ms,
                memory_limit_mb=cfg.embedded_pdp_memory_limit_mb,
            )
        path = ensure_embedded_policy_wasm(auto_build=cfg.embedded_pdp_auto_build_wasm)
        return OPAPolicy(
            str(path),
            fuel_limit=cfg.embedded_pdp_cpu_limit * 1_000_000,
            memory_limit_mb=cfg.embedded_pdp_memory_limit_mb,
        )

    def _data_snapshot(self) -> tuple[Dict[str, Any], int, bool]:
        with self._lock:
            return self._data, self._data_version, self._data_loaded

    def _generation_snapshot(self) -> int:
        with self._lock:
            return self._generation

    def _get_thread_policy(self) -> OPAPolicy | RegorusPolicy | None:
        return cast(OPAPolicy | RegorusPolicy | None, getattr(self._local, "policy", None))

    def _sync_data_if_needed(self, policy: OPAPolicy | RegorusPolicy) -> None:
        while True:
            local_version = cast(int, getattr(self._local, "policy_data_version", -1))
            data, data_version, data_loaded = self._data_snapshot()
            if local_version == data_version:
                return

            if data_loaded:
                policy.set_data(data)

            _, current_data_version, _ = self._data_snapshot()
            if data_version == current_data_version:
                self._local.policy_data_version = data_version
                return

    def get_policy(self) -> OPAPolicy | RegorusPolicy:
        """Get or create the current thread's policy runtime."""
        while True:
            generation = self._generation_snapshot()
            policy = self._get_thread_policy()
            policy_generation = cast(int, getattr(self._local, "policy_generation", -1))
            if policy is None or policy_generation != generation:
                policy = self._create_policy()
                self._local.policy = policy
                self._local.policy_generation = generation
                self._local.policy_data_version = -1

            self._sync_data_if_needed(policy)
            if generation == self._generation_snapshot():
                return policy

    def has_data(self) -> bool:
        """Return whether any policy data has been loaded."""
        return self._data_snapshot()[2]

    def published_data(self) -> tuple[Dict[str, Any], int] | None:
        """Return the published document and its version, or None before the first publication."""
        data, data_version, data_loaded = self._data_snapshot()
        return (data, data_version) if data_loaded else None

    def data_version(self) -> int:
        return self._data_snapshot()[1]

    def evaluated_version(self) -> int:
        return cast(int, self._local.policy_data_version)

    def set_data(self, data: dict[str, Any], expected_version: int) -> bool:
        """Install a candidate before publishing it to other threads."""
        validate_static_authz_data(data)
        generation = self._generation_snapshot()
        candidate = self._create_policy()
        candidate.set_data(data)
        with self._lock:
            if generation != self._generation:
                raise PolicyEngineError("Policy changed while refreshing authorization data")
            if self._data_version != expected_version:
                return False
            self._data = data
            self._data_loaded = True
            self._data_version += 1
            self._local.policy = candidate
            self._local.policy_generation = generation
            self._local.policy_data_version = self._data_version
            return True

    def reload(self) -> None:
        """Validate the replacement before invalidating the active runtime."""
        while True:
            generation = self._generation_snapshot()
            data, version, loaded = self._data_snapshot()
            candidate = self._create_policy()
            if loaded:
                candidate.set_data(data)
            with self._lock:
                if generation != self._generation or version != self._data_version:
                    continue
                self._generation += 1
                self._local.policy = candidate
                self._local.policy_generation = self._generation
                self._local.policy_data_version = version
                return

    def reset_for_testing(self) -> None:
        """Reset policy runtime state between tests."""
        with self._lock:
            self._data = {}
            self._data_loaded = False
            self._data_version += 1
            self._generation += 1
        self._clear_thread_policy()


_policy_runtime = _PolicyRuntimeManager()


def get_policy() -> OPAPolicy | RegorusPolicy:
    """Get or create the current thread's policy runtime."""
    return _policy_runtime.get_policy()


def set_policy_data(data: Dict[str, Any]) -> None:
    """Set policy data (principals, roles, etc.), deriving ``authz.scope_families`` for scopes.rego."""
    if not set_policy_data_if_version(data, get_policy_data_revision()):
        raise PolicyEngineError("Authorization data changed during policy refresh")


def get_published_policy_data() -> tuple[Dict[str, Any], int] | None:
    """Return the process-wide published policy document and its version, or None if none is loaded."""
    return _policy_runtime.published_data()


def get_published_policy_version() -> int:
    """Return the published policy version, or zero before publication."""
    published = _policy_runtime.published_data()
    return published[1] if published is not None else 0


def get_policy_data_revision() -> int:
    """Return the revision used for compare-and-swap, including before publication."""
    return _policy_runtime.data_version()


def set_policy_data_if_version(data: Dict[str, Any], expected_version: int) -> bool:
    """Like ``set_policy_data``, but only if the published version is still ``expected_version``."""
    return _policy_runtime.set_data(with_scope_families(data), expected_version)


def has_policy_data() -> bool:
    """Return whether the embedded PDP already holds a policy document."""
    return _policy_runtime.has_data()


def reload_policy() -> None:
    """Force each thread to rebuild its policy runtime on next access."""
    _policy_runtime.reload()


def _reset_policy_state_for_testing() -> None:
    """Reset module policy state between tests."""
    _policy_runtime.reset_for_testing()


def evaluate(entrypoint: str, input_data: dict[str, Any]) -> dict[str, Any]:
    """Evaluate a policy entrypoint."""
    return evaluate_with_version(entrypoint, input_data)[0]


def evaluate_with_version(entrypoint: str, input_data: dict[str, Any]) -> tuple[dict[str, Any], int]:
    """Return the decision and the data version used to compute it."""
    if entrypoint not in ENTRYPOINT_MAP:
        raise PolicyEngineError(f"Invalid entrypoint: {entrypoint}. Valid: {list(ENTRYPOINT_MAP.keys())}")

    try:
        policy = get_policy()
        result = policy.decision(entrypoint, input_data)
    except PolicyEngineError:
        raise
    except Exception as exc:
        logger.error("Embedded evaluator failed for %s (%s)", entrypoint, type(exc).__name__)
        raise PolicyEngineError(f"Policy evaluation failed for entrypoint '{entrypoint}'") from exc

    if not result:
        result = {
            "allow": {"allowed": False, "headers": {"X-NHX-Authorized": "false"}},
            "has_permissions": {"allowed": False},
            "has_role": {"has_role": False},
        }[entrypoint]
    return result, _policy_runtime.evaluated_version()


def validate_entrypoint(entrypoint: str) -> bool:
    return entrypoint in ENTRYPOINT_MAP


def get_valid_entrypoints() -> List[str]:
    return list(ENTRYPOINT_MAP.keys())
