# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Adapter for the optional native Regorus evaluator."""

import json
from collections.abc import Callable
from functools import lru_cache
from importlib import import_module
from pathlib import Path
from typing import Any, Protocol, cast

NATIVE_MODULE = "helix_regorus_pdp"
POLICY_DIRECTORY = Path(__file__).resolve().parents[1] / "policies"


class _NativeRuntime(Protocol):
    def set_data(self, data_json: str, /) -> None: ...
    def allow(self, input_json: str, /) -> str: ...
    def has_permissions(self, input_json: str, /) -> str: ...
    def has_role(self, input_json: str, /) -> str: ...


class _NativeProgram(Protocol):
    def runtime(self, time_limit_ms: int, memory_limit_bytes: int, /) -> _NativeRuntime: ...


@lru_cache(maxsize=1)
def load_program() -> _NativeProgram:
    modules = [(path.name, path.read_text(encoding="utf-8")) for path in sorted(POLICY_DIRECTORY.glob("*.rego"))]
    if not modules:
        raise RuntimeError(f"No Rego modules found in {POLICY_DIRECTORY}")

    # The optional wheel exposes its constructor through a native module.
    binding = import_module(NATIVE_MODULE)
    constructor = cast(Callable[[list[tuple[str, str]]], _NativeProgram], binding.PolicyProgram)
    return constructor(modules)


class RegorusPolicy:
    def __init__(self, program: _NativeProgram, *, time_limit_ms: int, memory_limit_mb: int) -> None:
        self._runtime = program.runtime(time_limit_ms, memory_limit_mb * 1024 * 1024)

    def set_data(self, data: dict[str, Any]) -> None:
        self._runtime.set_data(json.dumps(data, allow_nan=False, separators=(",", ":")))

    def decision(self, entrypoint: str, input_data: dict[str, Any]) -> dict[str, Any] | None:
        request = json.dumps(input_data, allow_nan=False, separators=(",", ":"))
        match entrypoint:
            case "allow":
                response = self._runtime.allow(request)
            case "has_permissions":
                response = self._runtime.has_permissions(request)
            case "has_role":
                response = self._runtime.has_role(request)
            case _:
                raise ValueError(f"Unknown authorization entrypoint {entrypoint!r}")

        result = json.loads(response)
        if result is not None and not isinstance(result, dict):
            raise ValueError("Regorus returned an invalid decision")
        return result
