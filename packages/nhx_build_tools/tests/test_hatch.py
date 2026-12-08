# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import importlib.util
import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from nhx_build_tools.hatch import (
    DEFAULT_DYNAMIC_VERSION,
    NhxDynamicVersionSource,
    _rewrite_metadata,
    apply_image_defaults,
    image_defaults_for_version,
    nhx_dynamic_versioning_config,
    read_bundle_force_include,
    read_bundle_shared_data,
)


def test_nhx_dynamic_versioning_config_uses_repo_defaults() -> None:
    config = nhx_dynamic_versioning_config()

    assert config.fallback_version == DEFAULT_DYNAMIC_VERSION
    assert config.vcs.value == "git"
    assert config.style is not None
    assert config.style.value == "pep440"
    assert config.pattern == "default-unprefixed"


def test_nhx_dynamic_versioning_config_allows_hatch_version_overrides() -> None:
    config = nhx_dynamic_versioning_config(
        {
            "source": "nhx-dynamic-versioning",
            "fallback-version": "9.9.9",
        }
    )

    assert config.fallback_version == "9.9.9"


def test_nhx_dynamic_version_source_honors_bypass(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("UV_DYNAMIC_VERSIONING_BYPASS", "1.2.3")

    version_source = NhxDynamicVersionSource(
        str(tmp_path),
        {"source": "nhx-dynamic-versioning"},
    )

    assert version_source.get_version_data() == {"version": "1.2.3"}


def test_read_bundle_force_include_adds_package_extra_includes(tmp_path: Path) -> None:
    root = tmp_path / "wrapper"
    root.mkdir()
    source = root / "pkg" / "src" / "pkg"
    source.mkdir(parents=True)
    extra = root / "pkg" / "config.yml"
    extra.write_text("x: y\n")
    (root / "pyproject.toml").write_text(
        """
[tool.bundle-package]
pkg = { source = "pkg/src/pkg", module = "pkg", force_include = { "../../config.yml" = "pkg/config.yml" } }
""".strip()
    )

    assert read_bundle_force_include(str(root)) == {
        str(source.resolve()): "pkg",
        str(extra.resolve()): "pkg/config.yml",
    }


def test_read_bundle_force_include_expands_package_extra_include_globs(tmp_path: Path) -> None:
    root = tmp_path / "wrapper"
    root.mkdir()
    source = root / "pkg" / "src" / "pkg"
    source.mkdir(parents=True)
    first = root / "pkg" / "agent.yml"
    second = root / "pkg" / "eval.yml"
    ignored = root / "pkg" / "data.json"
    first.write_text("x: y\n")
    second.write_text("x: z\n")
    ignored.write_text("{}\n")
    (root / "pyproject.toml").write_text(
        """
[tool.bundle-package]
pkg = { source = "pkg/src/pkg", module = "pkg", force_include = { "../../*.yml" = "pkg/" } }
""".strip()
    )

    assert read_bundle_force_include(str(root)) == {
        str(source.resolve()): "pkg",
        str(first.resolve()): "pkg/agent.yml",
        str(second.resolve()): "pkg/eval.yml",
    }


def test_read_bundle_force_include_rejects_glob_target_without_trailing_slash(tmp_path: Path) -> None:
    root = tmp_path / "wrapper"
    root.mkdir()
    source = root / "pkg" / "src" / "pkg"
    source.mkdir(parents=True)
    (root / "pkg" / "agent.yml").write_text("x: y\n")
    (root / "pyproject.toml").write_text(
        """
[tool.bundle-package]
pkg = { source = "pkg/src/pkg", module = "pkg", force_include = { "../../*.yml" = "pkg/agent.yml" } }
""".strip()
    )

    with pytest.raises(ValueError, match="Glob force_include target must end with '/'"):
        read_bundle_force_include(str(root))


def test_read_bundle_force_include_rejects_glob_target_collisions(tmp_path: Path) -> None:
    root = tmp_path / "wrapper"
    root.mkdir()
    source = root / "pkg" / "src" / "pkg"
    source.mkdir(parents=True)
    first = root / "pkg" / "first" / "config.yml"
    second = root / "pkg" / "second" / "config.yml"
    first.parent.mkdir()
    second.parent.mkdir()
    first.write_text("x: y\n")
    second.write_text("x: z\n")
    (root / "pyproject.toml").write_text(
        """
[tool.bundle-package]
pkg = { source = "pkg/src/pkg", module = "pkg", force_include = { "../../**/*.yml" = "pkg/" } }
""".strip()
    )

    with pytest.raises(ValueError, match="Glob force_include target collision"):
        read_bundle_force_include(str(root))


def test_read_bundle_shared_data_resolves_paths_relative_to_the_bundle_source(tmp_path: Path) -> None:
    root = tmp_path / "wrapper"
    (root / "pkg" / "src" / "pkg").mkdir(parents=True)
    (root / "pkg" / "adapter.json").write_text("{}")
    (root / "pyproject.toml").write_text(
        """
[tool.bundle-package]
pkg = { source = "pkg/src/pkg", module = "pkg", shared_data = { "../../adapter.json" = "share/x/adapter.json" } }
"""
    )

    assert read_bundle_shared_data(str(root)) == {
        str(root / "pkg" / "adapter.json"): "share/x/adapter.json",
    }


def test_read_bundle_shared_data_is_empty_without_declarations(tmp_path: Path) -> None:
    root = tmp_path / "wrapper"
    (root / "pkg" / "src" / "pkg").mkdir(parents=True)
    (root / "pyproject.toml").write_text(
        """
[tool.bundle-package]
pkg = { source = "pkg/src/pkg", module = "pkg" }
"""
    )

    assert read_bundle_shared_data(str(root)) == {}


def test_rewrite_metadata_replaces_bundled_requirements_with_self_extras() -> None:
    metadata = """Metadata-Version: 2.4
Name: nemo-helix
Requires-Dist: data-designer-nemo; extra == "nemo-data-designer-plugin"
Requires-Dist: switchyard; extra == "nemo-switchyard"
Requires-Dist: httpx>=0.28; extra == "nemo-switchyard"

"""

    rewritten = _rewrite_metadata(
        metadata,
        {"name": "nemo-helix"},
        {
            "data-designer-nemo": {},
            "switchyard": {},
        },
    )

    assert 'Requires-Dist: nemo-helix[data-designer-nemo] ; extra == "nemo-data-designer-plugin"' in rewritten
    assert 'Requires-Dist: nemo-helix[switchyard] ; extra == "nemo-switchyard"' in rewritten
    assert 'Requires-Dist: httpx>=0.28; extra == "nemo-switchyard"' in rewritten
    assert "Requires-Dist: data-designer-nemo" not in rewritten
    assert "Requires-Dist: switchyard" not in rewritten


@pytest.mark.parametrize(
    ("version", "expected"),
    [
        ("0.12.0", {"image_registry": "nvcr.io/nvidia/nemo-helix", "image_tag": "0.12.0"}),
        ("0.12.0rc1", {"image_registry": "nvcr.io/nvidia/nemo-helix", "image_tag": "0.12.0-rc1"}),
        ("0.12.0a2", {"image_registry": "nvcr.io/nvidia/nemo-helix", "image_tag": "0.12.0-a2"}),
        (
            "0.12.0.dev20261021000000",
            {"image_registry": "ghcr.io/nvidia-nemo/nemo-helix", "image_tag": "rc-20261021000000"},
        ),
        ("0.0.0", None),
        ("0.12.1.dev3+gabc1234", None),
        ("0.12.0.post1", None),
    ],
)
def test_image_defaults_for_version(version: str, expected: dict[str, str] | None) -> None:
    assert image_defaults_for_version(version) == expected


def test_apply_image_defaults_ships_a_stamp_file_for_a_release() -> None:
    build_data: dict = {"force_include": {"/src/pkg": "pkg"}}

    assert apply_image_defaults("0.12.0", build_data, "pkg/_image_defaults.json")

    (stamp_path,) = [
        source for source, target in build_data["force_include"].items() if target == "pkg/_image_defaults.json"
    ]
    assert json.loads(Path(stamp_path).read_text()) == {
        "image_registry": "nvcr.io/nvidia/nemo-helix",
        "image_tag": "0.12.0",
    }
    assert build_data["force_include"]["/src/pkg"] == "pkg"


def test_apply_image_defaults_leaves_development_builds_unstamped() -> None:
    build_data: dict = {"force_include": {}}

    assert not apply_image_defaults("0.12.1.dev3+gabc1234", build_data, "pkg/_image_defaults.json")
    assert build_data == {"force_include": {}}


NEMO_HELIX_ROOT = Path(__file__).parents[2] / "nemo_helix"


@pytest.mark.parametrize(
    ("target_version", "stamp_env", "expected"),
    [
        ("standard", None, {"image_registry": "nvcr.io/nvidia/nemo-helix", "image_tag": "0.12.0"}),
        ("standard", "false", None),
        ("editable", None, None),
    ],
    ids=["release-wheel", "opted-out", "editable"],
)
def test_nemo_helix_build_hook_stamps_release_wheels(
    monkeypatch: pytest.MonkeyPatch, target_version: str, stamp_env: str | None, expected: dict[str, str] | None
) -> None:
    spec = importlib.util.spec_from_file_location("nemo_helix_hatch_build", NEMO_HELIX_ROOT / "hatch_build.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    if stamp_env is None:
        monkeypatch.delenv(module.STAMP_IMAGE_DEFAULTS_ENV_VAR, raising=False)
    else:
        monkeypatch.setenv(module.STAMP_IMAGE_DEFAULTS_ENV_VAR, stamp_env)
    hook = module.CustomBuildHook(str(NEMO_HELIX_ROOT), {}, None, SimpleNamespace(version="0.12.0"), "", "wheel")
    monkeypatch.setattr(hook, "_build_studio_ui", lambda: None)
    build_data: dict = {}

    hook.initialize(target_version, build_data)

    stamps = [src for src, dst in build_data.get("force_include", {}).items() if dst == module.IMAGE_DEFAULTS_TARGET]
    assert [json.loads(Path(src).read_text()) for src in stamps] == ([expected] if expected else [])
