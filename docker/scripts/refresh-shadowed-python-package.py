#!/usr/bin/env python3
# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0
"""Replace shadowed system or Ray-vendored packages with the fixed venv copy.

Run using the source venv's interpreter. No downloads or dependency resolution:
copy the package, optional native-library directory, and matching distribution
metadata together. For Ray, refresh aiohttp's dependency set too: its bundled
yarl may be older than the version required by the fixed aiohttp.
"""

import argparse
import importlib.metadata
import shutil
import subprocess
import sys
import sysconfig
from pathlib import Path

MINIMUM_VERSIONS = {"certifi": "2026.10.19", "aiohttp": "3.14.5"}
RAY_VENDOR_PATH = Path("ray/_private/runtime_env/agent/thirdparty_files")
# Python 3.13 Gym locks supply this dependency closure. attrs also ships attr.
AIOHTTP_PACKAGES = (
    "aiohappyeyeballs",
    "aiosignal",
    "attrs",
    "frozenlist",
    "idna",
    "multidict",
    "propcache",
    "yarl",
    "aiohttp",
)
PACKAGE_MODULES = {name: (name,) for name in (*AIOHTTP_PACKAGES, "certifi")}
PACKAGE_MODULES["attrs"] = ("attr", "attrs")


def numeric_version(version: str) -> tuple[int, ...]:
    # These two pinned packages use numeric release versions; reject prereleases.
    return tuple(int(part) for part in version.split("."))


def distribution_info(site: Path, package: str) -> tuple[Path, str]:
    candidates = list(site.glob(f"{package}-*.dist-info"))
    if len(candidates) != 1:
        raise ValueError(f"Expected one {package} distribution in {site}, found {len(candidates)}")
    info = candidates[0]
    distribution = importlib.metadata.PathDistribution(info)
    if distribution.metadata["Name"].lower() != package:
        raise ValueError(f"Unexpected distribution name in {info}")
    return info, distribution.version


def ray_targets(roots: list[Path]) -> list[Path]:
    targets = {
        info.parent
        for root in roots
        for info in root.rglob("aiohttp-*.dist-info")
        if info.parent.as_posix().endswith("/" + RAY_VENDOR_PATH.as_posix())
    }
    if not targets:
        raise ValueError("No Ray-vendored aiohttp distributions found")
    return sorted(targets)


def remove(path: Path) -> None:
    if path.is_symlink() or path.is_file():
        path.unlink()
    elif path.exists():
        shutil.rmtree(path)


def refresh(source: Path, target: Path, package: str) -> str:
    source, target = source.resolve(), target.resolve()
    for module in PACKAGE_MODULES[package]:
        source_package, target_package = source / module, target / module
        if (
            source == target
            or source_package.is_relative_to(target_package)
            or target_package.is_relative_to(source_package)
        ):
            raise ValueError("Source and target package directories must not overlap")
    info, version = distribution_info(source, package)
    if package in MINIMUM_VERSIONS and numeric_version(version) < numeric_version(MINIMUM_VERSIONS[package]):
        raise ValueError(f"Source {package} {version} is older than {MINIMUM_VERSIONS[package]}")
    if not all((source / module).is_dir() for module in PACKAGE_MODULES[package]) or not target.is_dir():
        raise ValueError("Source package and target site-packages must exist")
    # Remove all stale metadata, not just the package code, so scanners see only
    # the replacement. Leave unrelated Ray-vendored distributions intact.
    for old in target.glob(f"{package}-*.dist-info"):
        remove(old)
    for name in (*PACKAGE_MODULES[package], f"{package}.libs"):
        remove(target / name)
        if (source / name).exists():
            shutil.copytree(source / name, target / name)
    shutil.copytree(info, target / info.name)
    _, installed_version = distribution_info(target, package)
    if installed_version != version:
        raise RuntimeError(f"Replacement version mismatch in {target}")
    return version


def verify_import(target: Path, package: str, version: str) -> None:
    # A fresh process avoids reusing an already-imported top-level package. For
    # Ray this also checks the replacement against its bundled dependencies.
    subprocess.run(
        [
            sys.executable,
            "-I",
            "-c",
            "import importlib, pathlib, sys; "
            "target = pathlib.Path(sys.argv[1]).resolve(); "
            "sys.path.insert(0, str(target)); "
            "module = importlib.import_module(sys.argv[2]); "
            "assert pathlib.Path(module.__file__).resolve().is_relative_to(target); "
            "assert module.__version__ == sys.argv[3]; "
            # Ray's agent imports aiohttp.web; importing only aiohttp misses
            # incompatible bundled yarl releases (missing query_to_pairs).
            "importlib.import_module('aiohttp.web') if sys.argv[2] == 'aiohttp' else None",
            str(target),
            package,
            version,
        ],
        check=True,
    )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--package", required=True, choices=MINIMUM_VERSIONS)
    destination = parser.add_mutually_exclusive_group(required=True)
    destination.add_argument("--target", type=Path)
    destination.add_argument("--ray-root", type=Path, action="append")
    args = parser.parse_args()
    if args.ray_root and args.package != "aiohttp":
        parser.error("--ray-root is only supported for aiohttp")
    source = Path(sysconfig.get_path("purelib"))
    targets = ray_targets(args.ray_root) if args.ray_root else [args.target]
    packages = AIOHTTP_PACKAGES if args.package == "aiohttp" else (args.package,)
    # Require the complete source set before modifying any targets.
    for package in packages:
        distribution_info(source, package)
    for target in targets:
        for package in packages:
            version = refresh(source, target, package)
            print(f"Refreshed {package} {version} in {target}")
        verify_import(target, args.package, version)


if __name__ == "__main__":
    main()
