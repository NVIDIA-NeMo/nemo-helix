# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import importlib.util
import sys
from pathlib import Path

import pytest

SPEC = importlib.util.spec_from_file_location(
    "refresh_shadowed_python_package", Path(__file__).parents[1] / "refresh-shadowed-python-package.py"
)
assert SPEC is not None and SPEC.loader is not None
refresh = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(refresh)


def package_files(site: Path, package: str, version: str) -> None:
    code = site / package
    code.mkdir(parents=True, exist_ok=True)
    (code / "__init__.py").write_text(f'__version__ = "{version}"\n')
    if package == "aiohttp":
        (code / "web.py").write_text("# Fake web module for isolated unit tests.\n")
    if package == "attrs":
        alias = site / "attr"
        alias.mkdir(exist_ok=True)
        (alias / "__init__.py").write_text("# attrs' legacy import name.\n")
    info = site / f"{package}-{version}.dist-info"
    info.mkdir()
    (info / "METADATA").write_text(f"Metadata-Version: 2.1\nName: {package}\nVersion: {version}\n")
    (info / "RECORD").write_text(f"{package}/__init__.py,,\n")


@pytest.mark.parametrize("package,old", [("certifi", "2026.7.22"), ("aiohttp", "3.14.3")])
def test_replaces_code_metadata_and_native_libraries(tmp_path: Path, package: str, old: str) -> None:
    source, target = tmp_path / "venv", tmp_path / "shadowed"
    fixed = refresh.MINIMUM_VERSIONS[package]
    package_files(source, package, fixed)
    package_files(target, package, old)
    (target / package / "obsolete.py").touch()
    (target / f"{package}-0.0.1.dist-info").mkdir()
    old_libs = target / f"{package}.libs"
    old_libs.mkdir()
    (old_libs / "obsolete.so").touch()
    new_libs = source / f"{package}.libs"
    new_libs.mkdir()
    (new_libs / "fixed.so").touch()
    package_files(target, "unrelated", "1.0")

    assert refresh.refresh(source, target, package) == fixed
    refresh.verify_import(target, package, fixed)
    assert (source / package / "__init__.py").read_bytes() == (target / package / "__init__.py").read_bytes()
    assert not (target / package / "obsolete.py").exists()
    assert sorted(p.name for p in target.glob(f"{package}-*.dist-info")) == [f"{package}-{fixed}.dist-info"]
    assert (target / f"{package}-{fixed}.dist-info" / "RECORD").exists()
    assert sorted(p.name for p in old_libs.iterdir()) == ["fixed.so"]
    assert (target / "unrelated" / "__init__.py").exists()
    # Refreshing twice is safe and leaves the original source unchanged.
    assert refresh.refresh(source, target, package) == fixed
    assert refresh.distribution_info(source, package)[1] == fixed


def test_ray_vendor_inside_source_site_packages_is_supported(tmp_path: Path) -> None:
    source = tmp_path / "site-packages"
    target = source / refresh.RAY_VENDOR_PATH
    package_files(source, "aiohttp", "3.14.5")
    package_files(target, "aiohttp", "3.14.3")
    assert refresh.refresh(source, target, "aiohttp") == "3.14.5"
    refresh.verify_import(target, "aiohttp", "3.14.5")
    assert refresh.distribution_info(source, "aiohttp")[1] == "3.14.5"


def test_stale_source_fails_before_modifying_target(tmp_path: Path) -> None:
    source, target = tmp_path / "venv", tmp_path / "system"
    package_files(source, "certifi", "2026.7.22")
    package_files(target, "certifi", "2026.7.22")
    with pytest.raises(ValueError, match="older than"):
        refresh.refresh(source, target, "certifi")
    assert refresh.distribution_info(target, "certifi")[1] == "2026.7.22"


@pytest.mark.parametrize("version", ["3.14.5rc1", "unknown"])
def test_unrecognized_source_version_is_rejected(tmp_path: Path, version: str) -> None:
    source, target = tmp_path / "venv", tmp_path / "system"
    package_files(source, "aiohttp", version)
    package_files(target, "aiohttp", "3.14.3")
    with pytest.raises(ValueError):
        refresh.refresh(source, target, "aiohttp")
    assert refresh.distribution_info(target, "aiohttp")[1] == "3.14.3"


def test_source_and_target_cannot_overlap(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="overlap"):
        refresh.refresh(tmp_path, tmp_path, "aiohttp")
    with pytest.raises(ValueError, match="overlap"):
        refresh.refresh(tmp_path, tmp_path / "aiohttp" / "child", "aiohttp")


def test_missing_source_or_target_fails(tmp_path: Path) -> None:
    source = tmp_path / "source"
    package_files(source, "aiohttp", "3.14.5")
    with pytest.raises(ValueError, match="must exist"):
        refresh.refresh(source, tmp_path / "missing", "aiohttp")
    (source / "aiohttp" / "__init__.py").unlink()
    (source / "aiohttp" / "web.py").unlink()
    (source / "aiohttp").rmdir()
    target = tmp_path / "target"
    target.mkdir()
    with pytest.raises(ValueError, match="must exist"):
        refresh.refresh(source, target, "aiohttp")


def test_finds_all_ray_environments_and_cache_copies(tmp_path: Path) -> None:
    roots = [tmp_path / "host", tmp_path / "components", tmp_path / "cache"]
    sites = [
        roots[0] / "lib/python3.13/site-packages",
        roots[1] / "resources_servers/mcqa/.venv/lib/python3.13/site-packages",
        roots[1] / "environment_servers/legacy_agent/.venv/lib/python3.13/site-packages",
        roots[2] / "archive-v0/opaque-id",
    ]
    vendors = [site / refresh.RAY_VENDOR_PATH for site in sites]
    for vendor in vendors:
        package_files(vendor, "aiohttp", "3.14.3")
        package_files(vendor, "multidict", "6.0")
    package_files(sites[0], "aiohttp", "3.14.5")
    assert refresh.ray_targets(roots) == sorted(vendors)
    # No silent success if upstream changes the vendoring layout.
    with pytest.raises(ValueError, match="No Ray-vendored"):
        refresh.ray_targets([tmp_path / "absent"])


def test_main_uses_source_interpreter_and_verifies_every_target(tmp_path: Path, monkeypatch) -> None:
    source, root = tmp_path / "source", tmp_path / "components"
    for package in refresh.AIOHTTP_PACKAGES:
        package_files(source, package, "3.14.5" if package == "aiohttp" else "1.0")
    vendors = [root / name / refresh.RAY_VENDOR_PATH for name in ("first", "second")]
    for vendor in vendors:
        package_files(vendor, "aiohttp", "3.14.3")
        package_files(vendor, "yarl", "0.9")
        package_files(vendor, "unrelated", "1.0")
    monkeypatch.setattr(refresh.sysconfig, "get_path", lambda name: str(source))
    monkeypatch.setattr(sys, "argv", ["refresh", "--package", "aiohttp", "--ray-root", str(root)])
    refresh.main()
    for vendor in vendors:
        assert refresh.distribution_info(vendor, "aiohttp")[1] == "3.14.5"
        assert refresh.distribution_info(vendor, "yarl")[1] == "1.0"
        assert (vendor / "attr" / "__init__.py").exists()
        assert (vendor / "unrelated" / "__init__.py").exists()
        assert not (vendor / "yarl-0.9.dist-info").exists()


def test_main_rejects_incomplete_dependency_set_before_changes(tmp_path: Path, monkeypatch) -> None:
    source, root = tmp_path / "source", tmp_path / "components"
    package_files(source, "aiohttp", "3.14.5")
    vendor = root / refresh.RAY_VENDOR_PATH
    package_files(vendor, "aiohttp", "3.14.3")
    monkeypatch.setattr(refresh.sysconfig, "get_path", lambda name: str(source))
    monkeypatch.setattr(sys, "argv", ["refresh", "--package", "aiohttp", "--ray-root", str(root)])
    with pytest.raises(ValueError, match="Expected one aiohappyeyeballs"):
        refresh.main()
    assert refresh.distribution_info(vendor, "aiohttp")[1] == "3.14.3"


def test_all_four_dockerfiles_refresh_after_trust_updates() -> None:
    docker = Path(__file__).parents[2]
    for name, invocation in [
        ("Dockerfile.nhx-customizer-tasks", "--package certifi --target /usr/local/lib/python3.12/dist-packages"),
        ("Dockerfile.nhx-unsloth-training", "--package certifi --target /usr/local/lib/python3.12/dist-packages"),
        ("Dockerfile.nhx-gym-tasks", "--package aiohttp --ray-root /opt/gym-venv"),
        ("gym-host/Dockerfile", "--package aiohttp --ray-root /opt/gym-host-venv"),
    ]:
        content = (docker / name).read_text()
        assert content.index("python3 /tmp/update-python-trust.py") < content.index(invocation)
        assert "source=docker/scripts/refresh-shadowed-python-package.py" in content
    host = (docker / "gym-host/Dockerfile").read_text()
    assert "--ray-root /opt/gym_venvs --ray-root /home/ubuntu/.cache/uv" in host
    assert host.index("--package aiohttp") < host.index("FROM ${NHX_PYTHON_IMAGE} AS runtime")
