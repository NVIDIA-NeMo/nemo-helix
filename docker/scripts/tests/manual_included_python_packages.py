# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0
"""Manual-only checks for included-package refresh; no Docker builds or pulls.

The filename deliberately does not match pytest's automatic discovery patterns.
Run explicitly from the repository root:

    uv run --no-project --with pytest pytest -c /dev/null \
        --confcutdir=docker/scripts/tests \
        docker/scripts/tests/manual_included_python_packages.py -q
"""

import importlib.util
import sys
from pathlib import Path

import pytest

SPEC = importlib.util.spec_from_file_location(
    "update_python_trust_included_packages", Path(__file__).parents[1] / "update-python-trust.py"
)
assert SPEC is not None and SPEC.loader is not None
trust = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(trust)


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
    fixed = trust.MINIMUM_VERSIONS[package]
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

    assert trust.refresh_distribution(source, target, package) == fixed
    trust.verify_import(target, package, fixed)
    assert (source / package / "__init__.py").read_bytes() == (target / package / "__init__.py").read_bytes()
    assert not (target / package / "obsolete.py").exists()
    assert sorted(p.name for p in target.glob(f"{package}-*.dist-info")) == [f"{package}-{fixed}.dist-info"]
    assert (target / f"{package}-{fixed}.dist-info" / "RECORD").exists()
    assert sorted(p.name for p in old_libs.iterdir()) == ["fixed.so"]
    assert (target / "unrelated" / "__init__.py").exists()
    assert trust.refresh_distribution(source, target, package) == fixed
    assert trust.distribution_info(source, package)[1] == fixed


def test_ray_vendor_inside_source_site_packages_is_supported(tmp_path: Path) -> None:
    source = tmp_path / "site-packages"
    target = source / trust.RAY_VENDOR_PATH
    package_files(source, "aiohttp", "3.14.5")
    package_files(target, "aiohttp", "3.14.3")
    assert trust.refresh_distribution(source, target, "aiohttp") == "3.14.5"
    trust.verify_import(target, "aiohttp", "3.14.5")
    assert trust.distribution_info(source, "aiohttp")[1] == "3.14.5"


def test_stale_source_fails_before_modifying_target(tmp_path: Path) -> None:
    source, target = tmp_path / "venv", tmp_path / "system"
    package_files(source, "certifi", "2026.7.22")
    package_files(target, "certifi", "2026.7.22")
    with pytest.raises(ValueError, match="older than"):
        trust.refresh_distribution(source, target, "certifi")
    assert trust.distribution_info(target, "certifi")[1] == "2026.7.22"


@pytest.mark.parametrize("version", ["3.14.5rc1", "unknown"])
def test_unrecognized_source_version_is_rejected(tmp_path: Path, version: str) -> None:
    source, target = tmp_path / "venv", tmp_path / "system"
    package_files(source, "aiohttp", version)
    package_files(target, "aiohttp", "3.14.3")
    with pytest.raises(ValueError):
        trust.refresh_distribution(source, target, "aiohttp")
    assert trust.distribution_info(target, "aiohttp")[1] == "3.14.3"


def test_source_and_target_cannot_overlap(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="overlap"):
        trust.refresh_distribution(tmp_path, tmp_path, "aiohttp")
    with pytest.raises(ValueError, match="overlap"):
        trust.refresh_distribution(tmp_path, tmp_path / "aiohttp" / "child", "aiohttp")


def test_missing_source_or_target_fails(tmp_path: Path) -> None:
    source = tmp_path / "source"
    package_files(source, "aiohttp", "3.14.5")
    with pytest.raises(ValueError, match="must exist"):
        trust.refresh_distribution(source, tmp_path / "missing", "aiohttp")
    (source / "aiohttp" / "__init__.py").unlink()
    (source / "aiohttp" / "web.py").unlink()
    (source / "aiohttp").rmdir()
    target = tmp_path / "target"
    target.mkdir()
    with pytest.raises(ValueError, match="must exist"):
        trust.refresh_distribution(source, target, "aiohttp")


def test_finds_all_ray_environments_and_cache_copies(tmp_path: Path) -> None:
    roots = [tmp_path / "host", tmp_path / "components", tmp_path / "cache"]
    sites = [
        roots[0] / "lib/python3.13/site-packages",
        roots[1] / "resources_servers/mcqa/.venv/lib/python3.13/site-packages",
        roots[1] / "environment_servers/legacy_agent/.venv/lib/python3.13/site-packages",
        roots[2] / "archive-v0/opaque-id",
    ]
    vendors = [site / trust.RAY_VENDOR_PATH for site in sites]
    for vendor in vendors:
        package_files(vendor, "aiohttp", "3.14.3")
        package_files(vendor, "multidict", "6.0")
    package_files(sites[0], "aiohttp", "3.14.5")
    assert trust.ray_targets(roots) == sorted(vendors)
    with pytest.raises(ValueError, match="No Ray-vendored"):
        trust.ray_targets([tmp_path / "absent"])


def test_uses_source_interpreter_and_verifies_every_target(tmp_path: Path, monkeypatch) -> None:
    source, root, venv = tmp_path / "source", tmp_path / "components", tmp_path / "venv"
    for package in trust.AIOHTTP_PACKAGES:
        package_files(source, package, "3.14.5" if package == "aiohttp" else "1.0")
    vendors = [root / name / trust.RAY_VENDOR_PATH for name in ("first", "second")]
    for vendor in vendors:
        package_files(vendor, "aiohttp", "3.14.3")
        package_files(vendor, "yarl", "0.9")
        package_files(vendor, "unrelated", "1.0")
    (venv / "bin").mkdir(parents=True)
    (venv / "bin/python").symlink_to(sys.executable)

    def probe(command, **kwargs):
        assert command[0] == str(venv / "bin/python")
        assert "sysconfig" in command[-1]
        return str(source)

    monkeypatch.setattr(trust, "check_output", probe)
    trust.refresh_included_packages(venv, "aiohttp", vendors)
    for vendor in vendors:
        assert trust.distribution_info(vendor, "aiohttp")[1] == "3.14.5"
        assert trust.distribution_info(vendor, "yarl")[1] == "1.0"
        assert (vendor / "attr" / "__init__.py").exists()
        assert (vendor / "unrelated" / "__init__.py").exists()
        assert not (vendor / "yarl-0.9.dist-info").exists()


def test_rejects_incomplete_dependency_set_before_changes(tmp_path: Path, monkeypatch) -> None:
    source, root = tmp_path / "source", tmp_path / "components"
    package_files(source, "aiohttp", "3.14.5")
    vendor = root / trust.RAY_VENDOR_PATH
    package_files(vendor, "aiohttp", "3.14.3")
    monkeypatch.setattr(trust, "check_output", lambda *args, **kwargs: str(source))
    with pytest.raises(ValueError, match="Expected one aiohappyeyeballs"):
        trust.refresh_included_packages(tmp_path / "venv", "aiohttp", [vendor])
    assert trust.distribution_info(vendor, "aiohttp")[1] == "3.14.3"


@pytest.mark.parametrize("bundles_only", [False, True])
def test_main_attaches_replacements_after_upgrades(tmp_path: Path, monkeypatch, bundles_only: bool) -> None:
    system = tmp_path / "usr/local"
    target = system / "lib/python3.12/dist-packages"
    package_files(target, "certifi", "2026.7.22")
    host, components, cache = tmp_path / "host", tmp_path / "gym_venvs", tmp_path / "cache"
    vendors = [root / trust.RAY_VENDOR_PATH for root in (host, components, cache)]
    for vendor in vendors:
        package_files(vendor, "aiohttp", "3.14.3")
    python = tmp_path / "python"
    events = []
    argv = [
        "update-python-trust.py",
        "--root",
        str(system),
        "--root",
        str(components),
        "--refresh-system-certifi-from",
        str(tmp_path / "venv"),
        "--refresh-ray-aiohttp-from",
        str(host),
    ]
    if bundles_only:
        argv.append("--bundles-only")
    monkeypatch.setattr(sys, "argv", argv)
    monkeypatch.setattr(trust, "SOURCE_OUTPUT", tmp_path / "sources")
    monkeypatch.setattr(trust, "CACHE_ROOTS", (cache,))
    monkeypatch.setattr(trust, "python_environments", lambda _: [python])
    monkeypatch.setattr(trust, "update_bundles", lambda p: events.append("bundles"))
    monkeypatch.setattr(trust, "update_ensurepip", lambda p: events.append("ensurepip"))
    monkeypatch.setattr(trust, "refresh_included_packages", lambda *args: events.append(args))
    trust.main()
    assert events == [
        "bundles",
        "ensurepip",
        (tmp_path / "venv", "certifi", [target]),
        (host, "aiohttp", sorted(vendors)),
    ]


def test_existing_invocations_leave_included_packages_unchanged(tmp_path: Path, monkeypatch) -> None:
    package_files(tmp_path / "lib/python3.12/dist-packages", "certifi", "2026.7.22")
    monkeypatch.setattr(sys, "argv", ["update-python-trust.py", "--root", str(tmp_path), "--bundles-only"])
    monkeypatch.setattr(trust, "SOURCE_OUTPUT", tmp_path / "sources")
    monkeypatch.setattr(trust, "python_environments", lambda _: [])
    monkeypatch.setattr(trust, "refresh_included_packages", lambda *args: pytest.fail("Not opted in"))
    trust.main()


def test_all_four_dockerfiles_extend_existing_trust_invocations() -> None:
    docker = Path(__file__).parents[2]
    for name, invocation in [
        ("Dockerfile.nhx-customizer-tasks", '--refresh-system-certifi-from "${VIRTUAL_ENV}"'),
        ("Dockerfile.nhx-unsloth-training", '--refresh-system-certifi-from "${VIRTUAL_ENV}"'),
        ("Dockerfile.nhx-gym-tasks", "--refresh-ray-aiohttp-from /opt/gym-venv"),
    ]:
        content = (docker / name).read_text()
        assert f"python3 /tmp/update-python-trust.py \\\n        {invocation}" in content
        assert "refresh-shadowed-python-package.py" not in content
    host = (docker / "gym-host/Dockerfile").read_text()
    assert "refresh-shadowed-python-package.py" not in host
    # The host can omit Ray. Only request the refresh when its vendored aiohttp is present.
    guard = host.index('if [ -n "$(find /opt/gym-host-venv')
    refresh = host.index("set -- --refresh-ray-aiohttp-from /opt/gym-host-venv")
    invoke = host.index('python3 /tmp/update-python-trust.py "$@"')
    assert "*/ray/_private/runtime_env/agent/thirdparty_files/aiohttp-*.dist-info" in host[guard:refresh]
    assert host.index("set --;") < guard < refresh < host.index("fi;", refresh) < invoke
    assert invoke < host.index("FROM ${NHX_PYTHON_IMAGE} AS runtime")
