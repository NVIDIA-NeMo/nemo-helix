# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Tests for permission vs scope format validation."""

from pathlib import Path

import pytest
import yaml
from nemo_helix_plugin.authz_format import (
    is_valid_nhx_scope_id,
    is_valid_permission_id,
    is_wildcard_permission,
    validate_nhx_scope_strings_for_config,
    validate_permission_strings,
    validate_static_authz_data,
)
from nhx.common.auth.exceptions import InvalidPermissionFormatError, InvalidScopeFormatError
from pydantic import JsonValue


class TestPermissionPatterns:
    def test_valid_permissions(self) -> None:
        assert is_valid_permission_id("secrets.read")
        assert is_valid_permission_id("models.create")
        assert is_valid_permission_id("data-designer.jobs.read")
        assert is_valid_permission_id("inference.gateway.model.exec")
        assert is_valid_permission_id("models.trust-remote-code.set")

    def test_invalid_permissions(self) -> None:
        assert not is_valid_permission_id("secrets:read")
        assert not is_valid_permission_id("read")
        assert not is_valid_permission_id("")
        assert not is_valid_permission_id("foo..bar")


class TestScopePatterns:
    def test_valid_nhx_scopes(self) -> None:
        assert is_valid_nhx_scope_id("secrets:read")
        assert is_valid_nhx_scope_id("platform:write")
        assert is_valid_nhx_scope_id("data-designer:read")

    def test_invalid_nhx_scopes(self) -> None:
        assert not is_valid_nhx_scope_id("secrets.read")
        assert not is_valid_nhx_scope_id("read")
        assert not is_valid_nhx_scope_id("")


class TestValidatePermissionStrings:
    def test_rejects_colon_syntax(self) -> None:
        with pytest.raises(InvalidPermissionFormatError, match="dots"):
            validate_permission_strings(["secrets:read"], context="test")

    def test_rejects_malformed(self) -> None:
        with pytest.raises(InvalidPermissionFormatError, match="dot-separated"):
            validate_permission_strings(["invalid"], context="test")

    def test_accepts_valid_list(self) -> None:
        validate_permission_strings(["secrets.read", "models.create"], context="test")

    def test_accepts_role_wildcard_star(self) -> None:
        """ServiceSystem / OPA uses '*' alone to mean all permissions (see static-authz.yaml)."""
        validate_permission_strings(["*"], context="test")
        validate_permission_strings(["secrets.read", "*"], context="test")
        assert is_wildcard_permission("*")
        assert not is_wildcard_permission("**")


class TestValidateScopeStringsForConfig:
    def test_rejects_permission_syntax(self) -> None:
        with pytest.raises(InvalidScopeFormatError, match="colons"):
            validate_nhx_scope_strings_for_config(["secrets.read"], context="test")

    def test_rejects_bad_scope(self) -> None:
        with pytest.raises(InvalidScopeFormatError, match="area:action"):
            validate_nhx_scope_strings_for_config(["badscope"], context="test")

    def test_accepts_valid(self) -> None:
        validate_nhx_scope_strings_for_config(["secrets:read", "platform:read"], context="test")


class TestValidateStaticAuthzData:
    def test_valid_minimal_structure(self) -> None:
        data = {
            "authz": {
                "roles": {
                    "Viewer": {
                        "permissions": ["secrets.read"],
                    }
                },
                "endpoints": {
                    "/api/x": {
                        "get": {
                            "direct": {"actor_perms": ["secrets.read"]},
                            "delegated": {"actor_perms": [], "subject_perms": ["secrets.read"]},
                            "scopes": ["secrets:read", "platform:read"],
                        }
                    }
                },
            }
        }
        validate_static_authz_data(data)

    def test_invalid_role_permission(self) -> None:
        data = {
            "authz": {
                "roles": {"Viewer": {"permissions": ["secrets:read"]}},
                "endpoints": {},
            }
        }
        with pytest.raises(InvalidPermissionFormatError):
            validate_static_authz_data(data)

    def test_valid_caller_kinds_pass(self) -> None:
        data = {
            "authz": {
                "roles": {},
                "endpoints": {
                    "/apis/x/v2/thing": {
                        "get": {
                            "direct": {"actor_perms": ["x.read"]},
                            "delegated": {"actor_perms": [], "subject_perms": ["x.read"]},
                            "callers": ["principal", "service_principal"],
                        },
                    }
                },
            }
        }
        validate_static_authz_data(data)

    def test_invalid_caller_kind_raises(self) -> None:
        # A hand-edited static-authz.yaml with an unknown caller kind is caught at load/build,
        # rather than failing silently in policy checks (the caller validator is now wired in).
        data = {
            "authz": {
                "roles": {},
                "endpoints": {
                    "/apis/x/v2/thing": {
                        "get": {
                            "direct": {"actor_perms": ["x.read"]},
                            "delegated": {"actor_perms": [], "subject_perms": ["x.read"]},
                            "callers": ["anon"],
                        },
                    }
                },
            }
        }
        with pytest.raises(ValueError, match="Invalid caller kind"):
            validate_static_authz_data(data)


@pytest.mark.parametrize("allowed", ["service:controller", ["service:unregistered"]])
def test_restricted_service_endpoint_rejects_invalid_grants(allowed: str | list[str]) -> None:
    data = {
        "authz": {
            "roles": {"Controller": {"permissions": ["models.read"]}},
            "restricted_service_roles": {"service:controller": "Controller"},
            "endpoints": {
                "/apis/models/v2/example": {
                    "get": {"direct": {"actor_perms": ["models.read"]}, "allowed_restricted_services": allowed}
                }
            },
        }
    }
    with pytest.raises(ValueError, match="allowed_restricted_services"):
        validate_static_authz_data(data)


@pytest.mark.parametrize("value", [True, "true"])
def test_exclusive_restricted_service_method_needs_a_valid_allowlist(value: bool | str) -> None:
    data = {
        "authz": {
            "endpoints": {
                "/apis/models/v2/example": {"get": {"direct": {"actor_perms": []}, "restricted_services_only": value}}
            }
        }
    }
    with pytest.raises(ValueError, match="restricted_services_only"):
        validate_static_authz_data(data)


def test_restricted_service_role_must_exist() -> None:
    data = {"authz": {"restricted_service_roles": {"service:controller": "Missing"}}}
    with pytest.raises(ValueError, match="Unknown role"):
        validate_static_authz_data(data)


def test_shipped_static_authz_yaml_passes_validation() -> None:
    """Regression: real static-authz.yaml must satisfy format checks."""
    path = Path(__file__).resolve().parents[4] / "services/core/auth/src/nhx/core/auth/assets/static-authz.yaml"
    assert path.is_file(), f"expected {path}"
    with open(path, encoding="utf-8") as f:
        data = yaml.safe_load(f)
    validate_static_authz_data(data)
    for methods in data["authz"]["endpoints"].values():
        for declaration in methods.values():
            assert "permissions" not in declaration
            assert declaration.get("deny") is True or "direct" in declaration or "delegated" in declaration


def test_explicit_deny_does_not_require_authorization_branches() -> None:
    declaration = {"deny": True}
    validate_static_authz_data({"authz": {"endpoints": {"/api/reserved": {"get": declaration}}}})
    assert declaration == {"deny": True}


@pytest.mark.parametrize(
    "branch",
    [
        None,
        {},
        {"subject_perms": []},
        {"actor_perms": "entities.read"},
        {"actor_perms": [], "subject_perms": [False]},
        {"actor_perms": [], "fallback": True},
    ],
)
def test_malformed_delegated_requirements_fail_validation(branch: JsonValue) -> None:
    with pytest.raises(ValueError, match="delegated"):
        validate_static_authz_data({"authz": {"endpoints": {"/api/x": {"get": {"delegated": branch}}}}})


def test_explicit_requirement_permission_formats_and_empty_lists() -> None:
    validate_static_authz_data(
        {
            "authz": {
                "endpoints": {
                    "/api/x": {
                        "get": {
                            "direct": {"actor_perms": ["entities.read"]},
                            "delegated": {"actor_perms": ["entities.read"], "subject_perms": []},
                        }
                    }
                }
            }
        }
    )
    with pytest.raises(InvalidPermissionFormatError):
        validate_static_authz_data(
            {
                "authz": {
                    "endpoints": {
                        "/api/x": {
                            "get": {
                                "delegated": {"actor_perms": [], "subject_perms": ["iam:read"]},
                            }
                        }
                    }
                }
            }
        )
    with pytest.raises(ValueError, match="direct"):
        validate_static_authz_data(
            {
                "authz": {
                    "endpoints": {
                        "/api/x": {
                            "get": {
                                "direct": {"actor_perms": [], "subject_perms": []},
                            }
                        }
                    }
                }
            }
        )


def test_explicit_branches_cannot_mix_with_inferred_declarations() -> None:
    with pytest.raises(ValueError, match="shorthand"):
        validate_static_authz_data(
            {
                "authz": {
                    "endpoints": {
                        "/api/x": {
                            "get": {
                                "permissions": ["iam.read"],
                                "direct": {"actor_perms": []},
                            }
                        }
                    }
                }
            }
        )


@pytest.mark.parametrize("declaration", [{"permissions": []}, {"permissions": ["iam.read"]}])
def test_endpoint_permission_shorthand_is_rejected(declaration: dict[str, JsonValue]) -> None:
    with pytest.raises(ValueError, match="shorthand"):
        validate_static_authz_data({"authz": {"endpoints": {"/api/x": {"get": declaration}}}})


@pytest.mark.parametrize("methods", [None, {"get": None}, {"get": {}}])
def test_malformed_known_endpoint_is_rejected(methods: JsonValue) -> None:
    with pytest.raises(ValueError, match="explicit"):
        validate_static_authz_data({"authz": {"endpoints": {"/api/known": methods}}})


def test_validation_does_not_fill_missing_branches() -> None:
    direct = {"direct": {"actor_perms": ["entities.read"]}}
    delegated = {"delegated": {"actor_perms": [], "subject_perms": ["iam.create"]}}
    validate_static_authz_data({"authz": {"endpoints": {"/api/x": {"get": direct, "post": delegated}}}})
    assert "delegated" not in direct
    assert "direct" not in delegated


@pytest.mark.parametrize(
    "constraints",
    [
        None,
        {"service:unknown": {"direct": [{"name": "x"}]}},
        {"service:controller": {}},
        {"service:controller": {"delegated": [{"name": "x"}]}},
        {"service:controller": {"direct": []}},
        {"service:controller": {"direct": [{}]}},
        {"service:controller": {"direct": [{"typo": "x"}]}},
        {"service:controller": {"direct": [{"name": None}]}},
    ],
)
def test_reject_invalid_service_constraints(constraints: JsonValue) -> None:
    op = {
        "direct": {"actor_perms": []},
        "allowed_restricted_services": ["service:controller"],
        "restricted_service_constraints": constraints,
    }
    data = {
        "authz": {
            "roles": {"Controller": {"permissions": []}},
            "restricted_service_roles": {"service:controller": "Controller"},
            "endpoints": {"/apis/example/{name}": {"get": op}},
        }
    }
    with pytest.raises(ValueError, match="restricted_service_constraints"):
        validate_static_authz_data(data)


@pytest.mark.parametrize(
    ("suffix", "parameter", "value", "accepted"),
    [
        ("{name}", "name", "v1", True),
        ("{name}", "name", "v1?more", True),
        ("{name}", "name", "v1/models", False),
        ("{name}", "name", "", False),
        ("{rest:path}", "rest", "v1/models", True),
        ("{rest:path}", "rest", "", True),
        ("{rest:path}", "rest:path", "v1/models", False),
        ("-/{trailing_uri:path}", "trailing_uri", "v1/models", True),
        ("-/{trailing_uri}", "trailing_uri", "v1/models", False),
        ("-/{trailing_uri:path}", "trailing_uri", "", True),
        ("-/{trailing_uri}", "trailing_uri", "", False),
        ("-/v1/{name}", "name", "v1/models", False),
        ("{model:path}/-/{tail:path}", "model", "org/model", True),
        ("{item:int}.json", "item", "007", True),
        ("{item:int}.json", "item", "-7", False),
        ("{item:float}", "item", "12.5", True),
        ("{item:float}", "item", "NaN", False),
        ("{item:uuid}", "item", "de305d54-75b4-431b-adb2-eb6b9e546014", True),
        ("{item:uuid}", "item", "not-a-uuid", False),
        ("{item:unknown}", "item", "anything", False),
        ("{item}/{item}", "item", "x", False),
        ("prefix-{item}", "item", "x", True),
        ("{bad-name}", "bad-name", "x", False),
    ],
)
def test_service_constraints_use_route_parameter_types(suffix: str, parameter: str, value: str, accepted: bool) -> None:
    operation = {
        "direct": {"actor_perms": []},
        "allowed_restricted_services": ["service:controller"],
        "restricted_service_constraints": {
            "service:controller": {"direct": [{"workspace": "system", parameter: value}]}
        },
    }
    data = {
        "authz": {
            "roles": {"Controller": {"permissions": []}},
            "restricted_service_roles": {"service:controller": "Controller"},
            "endpoints": {"/apis/example/{workspace}/" + suffix: {"get": operation}},
        }
    }
    if accepted:
        validate_static_authz_data(data)
    else:
        with pytest.raises(ValueError, match="restricted_service_constraints"):
            validate_static_authz_data(data)


@pytest.mark.parametrize("key", [123, None, True])
def test_endpoint_requires_a_string_template(key: int | bool | None) -> None:
    data = {"authz": {"endpoints": {key: {"get": {"direct": {"actor_perms": []}}}}}}
    with pytest.raises(ValueError, match="must use a string route template"):
        validate_static_authz_data(data)
