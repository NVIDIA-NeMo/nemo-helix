#!/usr/bin/env python3
# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0
"""Update Python CA bundles, included package copies, and embedded Go clients."""

import argparse
import base64
import csv
import functools
import hashlib
import importlib.metadata
import io
import json
import os
import re
import runpy
import shutil
import stat
import sys
import tarfile
import tempfile
from pathlib import Path
from platform import machine
from shutil import which
from subprocess import DEVNULL, CalledProcessError, check_output
from subprocess import run as run_process
from urllib.request import urlopen

ROOTS = (
    "/app/.venv",
    "/opt/venv",
    "/opt/gym-venv",
    "/opt/gym-host-venv",
    "/opt/nemo_rl_venv",
    "/opt/ray_venvs",
    "/opt/gym_venvs",
    "/opt/cpython",
    "/usr/local",
    "/usr/lib/python3/dist-packages",
    "/root/.local/share/uv/python",
    "/app/.garak_venv",
)
SOURCE_OUTPUT = Path("/usr/share/nemo-helix/source-distributions/rebuilt-wandb")
CACHE_ROOTS = (Path("/opt/uv_cache"), Path("/home/ubuntu/.cache/uv"))
FIXED_PACKAGES = {"certifi": "2026.10.19", "pip": "26.2.2", "uv": "0.13.4"}
MINIMUM_VERSIONS = {"certifi": FIXED_PACKAGES["certifi"], "aiohttp": "3.14.5"}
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
PACKAGE_MODULES: dict[str, tuple[str, ...]] = {name: (name,) for name in (*AIOHTTP_PACKAGES, "certifi")}
PACKAGE_MODULES["attrs"] = ("attr", "attrs")
# W&B 0.31.1 requires Go 1.27.4; keep every Docker rebuild mount aligned.
WANDB_GO_VERSION = "1.27.4"


def source_collection_enabled() -> bool:
    return os.environ.get("NHX_COLLECT_SOURCES", "0").strip().lower() in {"1", "true", "yes", "on"}


@functools.cache
def fixed_pip_wheel() -> bytes:
    with urlopen("https://pypi.org/pypi/pip/26.2.2/json", timeout=120) as response:
        metadata = json.load(response)
    wheel = next(file for file in metadata["urls"] if file["filename"] == "pip-26.2.2-py3-none-any.whl")
    with urlopen(wheel["url"], timeout=120) as response:
        data = response.read()
    if hashlib.sha256(data).hexdigest() != wheel["digests"]["sha256"]:
        raise ValueError("pip bootstrap wheel checksum mismatch")
    return data


def update_ensurepip(python: Path) -> None:
    origin = check_output(
        [
            str(python),
            "-c",
            "import importlib.util; s=importlib.util.find_spec('ensurepip'); print(s.origin if s else '')",
        ],
        text=True,
    ).strip()
    if not origin:
        return
    module = Path(origin)
    bundled = module.parent / "_bundled"
    if not bundled.is_dir():
        return
    content = module.read_text()
    updated, count = re.subn(r'(?m)^_PIP_VERSION = [\'"][^\'"]+[\'"]', '_PIP_VERSION = "26.2.2"', content)
    if count != 1:
        raise ValueError(f"Unrecognized ensurepip version declaration: {module}")
    wheel = bundled / "pip-26.2.2-py3-none-any.whl"
    if content == updated and wheel.exists():
        return
    wheel.write_bytes(fixed_pip_wheel())
    module.write_text(updated)
    for old in bundled.glob("pip-*.whl"):
        if old != wheel:
            old.unlink()


def python_environments(roots: list[Path]) -> list[Path]:
    interpreters = {Path(which("python3") or which("python") or "/usr/bin/python3")}
    for root in roots:
        if not root.exists():
            continue
        for config in root.rglob("pyvenv.cfg"):
            python = config.parent / "bin/python"
            if python.exists():
                interpreters.add(python)
        for python in root.rglob("bin/python3"):
            if python.is_file():
                interpreters.add(python)
    return sorted(interpreters)


def update_bundles(python: Path) -> None:
    probe = check_output(
        [
            str(python),
            "-c",
            "import importlib.metadata,json; "
            "print(json.dumps([name.lower() for d in importlib.metadata.distributions() "
            "if (name := d.metadata.get('Name'))]))",
        ],
        text=True,
    )
    installed = set(json.loads(probe))
    requirements = [
        pin
        for name, pin in ((name, f"{name}=={version}") for name, version in FIXED_PACKAGES.items())
        if name in installed
    ]
    if requirements:
        run_process(
            [
                "/usr/local/bin/uv",
                "pip",
                "install",
                "--directory",
                "/tmp",
                "--python",
                str(python),
                "--break-system-packages",
                "--no-deps",
                "--link-mode",
                "copy",
                *requirements,
            ],
            check=True,
        )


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


def remove_package_path(path: Path) -> None:
    if path.is_symlink() or path.is_file():
        path.unlink()
    elif path.exists():
        shutil.rmtree(path)


def refresh_distribution(source: Path, target: Path, package: str) -> str:
    """Copy fixed code and metadata, detaching old cached/shared package files."""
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
    # Remove stale metadata as well as code. Preserve unrelated distributions.
    for old in target.glob(f"{package}-*.dist-info"):
        remove_package_path(old)
    for name in (*PACKAGE_MODULES[package], f"{package}.libs"):
        remove_package_path(target / name)
        if (source / name).exists():
            shutil.copytree(source / name, target / name)
    shutil.copytree(info, target / info.name)
    _, installed_version = distribution_info(target, package)
    if installed_version != version:
        raise RuntimeError(f"Replacement version mismatch in {target}")
    return version


def verify_import(target: Path, package: str, version: str, python: Path = Path(sys.executable)) -> None:
    # A fresh process avoids reusing top-level imports. aiohttp.web also checks
    # compatibility with bundled yarl (older versions lack query_to_pairs).
    run_process(
        [
            str(python),
            "-I",
            "-c",
            "import importlib, pathlib, sys; "
            "target = pathlib.Path(sys.argv[1]).resolve(); "
            "sys.path.insert(0, str(target)); "
            "module = importlib.import_module(sys.argv[2]); "
            "assert pathlib.Path(module.__file__).resolve().is_relative_to(target); "
            "assert module.__version__ == sys.argv[3]; "
            "importlib.import_module('aiohttp.web') if sys.argv[2] == 'aiohttp' else None",
            str(target),
            package,
            version,
        ],
        check=True,
    )


def refresh_included_packages(venv: Path, package: str, targets: list[Path]) -> None:
    """Reuse fixed venv packages without another download or resolution step."""
    python = venv / "bin/python"
    source = Path(
        check_output(
            [str(python), "-I", "-c", "import sysconfig; print(sysconfig.get_path('purelib'))"],
            text=True,
        ).strip()
    )
    packages = AIOHTTP_PACKAGES if package == "aiohttp" else (package,)
    # Require a complete, fixed source set before changing any included copies.
    for name in packages:
        _, version = distribution_info(source, name)
        if name in MINIMUM_VERSIONS and numeric_version(version) < numeric_version(MINIMUM_VERSIONS[name]):
            raise ValueError(f"Source {name} {version} is older than {MINIMUM_VERSIONS[name]}")
        if not all((source / module).is_dir() for module in PACKAGE_MODULES[name]):
            raise ValueError(f"Source package is incomplete: {name}")
    for target in targets:
        for name in packages:
            version = refresh_distribution(source, target, name)
            print(f"Refreshed {name} {version} in {target}", flush=True)
        verify_import(target, package, version, python)


def download_sdist(version: str, destination: Path) -> Path:
    with urlopen(f"https://pypi.org/pypi/wandb/{version}/json", timeout=120) as response:
        metadata = json.load(response)
    source = next(file for file in metadata["urls"] if file["packagetype"] == "sdist")
    with urlopen(source["url"], timeout=120) as response:
        data = response.read()
    if hashlib.sha256(data).hexdigest() != source["digests"]["sha256"]:
        raise ValueError(f"wandb {version} source checksum mismatch")
    archive = destination / source["filename"]
    archive.write_bytes(data)
    if source_collection_enabled():
        shutil.copy2(archive, SOURCE_OUTPUT / archive.name)
    return archive


def collect_go_sources(binary: Path) -> None:
    run_process(
        [
            sys.executable,
            "/tmp/collect-go-module-sources.py",
            "--binary",
            str(binary),
            "--output",
            str(SOURCE_OUTPUT),
        ],
        check=True,
    )


def has_patched_go(binary: Path) -> bool:
    try:
        info = check_output(["/usr/local/go/bin/go", "version", "-m", str(binary)], text=True, stderr=DEVNULL)
    except (CalledProcessError, OSError):
        return False
    version = re.search(r": go(\d+)\.(\d+)\.(\d+)$", info.partition("\n")[0])
    if version is None:
        return False
    major, minor, patch = map(int, version.groups())
    return major == 1 and ((minor == 26 and patch >= 10) or (minor == 27 and patch >= 3) or minor > 27)


def rebuild_wandb(version: str, work: Path) -> Path:
    directory = work / version
    directory.mkdir()
    archive = download_sdist(version, directory)
    with tarfile.open(archive, mode="r:gz") as tar:
        tar.extractall(directory, filter="data")
    source = next(path for path in directory.iterdir() if path.is_dir())
    output = directory / "wandb-core"
    previous = Path.cwd()
    try:
        os.chdir(source)
        hook = runpy.run_path(str(source / "core/hatch.py"))
        hook["build_wandb_core"](
            go_binary=Path("/usr/local/go/bin/go"),
            output_path=output,
            with_code_coverage=False,
            with_race_detection=False,
            with_cgo=False,
            wandb_commit_sha=None,
            target_system="linux",
            target_arch={"x86_64": "amd64", "aarch64": "arm64"}[machine()],
        )
    finally:
        os.chdir(previous)
    version_info = check_output(["/usr/local/go/bin/go", "version", "-m", str(output)], text=True)
    if version_info.splitlines()[0].split()[-1] != f"go{WANDB_GO_VERSION}":
        raise ValueError(f"Unexpected wandb-core toolchain: {version_info}")
    if source_collection_enabled():
        collect_go_sources(output)
    return output


def replace_binary(binary: Path, source: Path, record: Path) -> None:
    # Detach symlinks/hardlinks before replacing a cached or shared wheel file.
    binary.unlink()
    shutil.copyfile(source, binary)
    binary.chmod(0o755)
    if record.is_file():
        rows = list(csv.reader(io.StringIO(record.read_text())))
        digest = base64.urlsafe_b64encode(hashlib.sha256(binary.read_bytes()).digest()).decode().rstrip("=")
        for row in rows:
            if row[0] == "wandb/bin/wandb-core":
                row[1:] = [f"sha256={digest}", str(binary.stat().st_size)]
        # The RECORD can itself be a shared cache symlink.
        record.unlink()
        with record.open("w", newline="") as handle:
            csv.writer(handle).writerows(rows)


def prune_cache_files(cache: Path) -> None:
    """Evict uv's deduplication store without deleting prefetched archive files."""
    # archive-v0 owns hardlinks to these files, not symlinks. Removing the store
    # entry leaves those archive/install hardlinks intact. Do not gate eviction
    # on st_nlink: layered filesystems can retain lower-layer links after an
    # archive binary is replaced. That left the old W&B executable in the image.
    # Do not use full `uv cache prune`: RL ships archives used by prefetched venvs.
    for path in (cache / "files-v0").rglob("*"):
        info = path.lstat()
        if stat.S_ISREG(info.st_mode):
            path.unlink()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", action="append", type=Path)
    parser.add_argument(
        "--bundles-only", action="store_true", help="Update Python bundles without rebuilding Go clients"
    )
    parser.add_argument(
        "--refresh-system-certifi-from",
        type=Path,
        help="Copy fixed certifi from this venv into the NGC system site-packages",
    )
    parser.add_argument(
        "--refresh-ray-aiohttp-from",
        type=Path,
        help="Copy this Gym venv's fixed aiohttp dependency set into Ray's bundled copies",
    )
    args = parser.parse_args()
    SOURCE_OUTPUT.mkdir(parents=True, exist_ok=True)
    roots = args.root or [Path(root) for root in ROOTS]
    environment_roots = roots.copy()
    for python in python_environments(roots):
        update_bundles(python)
        update_ensurepip(python)
    # Opt-in on the existing image invocations: do not change unrelated images
    # that use this helper with different Ray or Python dependency sets.
    if args.refresh_system_certifi_from:
        targets = [
            info.parent
            for root in roots
            for info in root.rglob("certifi-*.dist-info")
            if info.parent.name == "dist-packages" and re.fullmatch(r"python\d+\.\d+", info.parent.parent.name)
        ]
        if not targets:
            raise ValueError("No system certifi distribution found")
        refresh_included_packages(args.refresh_system_certifi_from, "certifi", sorted(set(targets)))
    if args.refresh_ray_aiohttp_from:
        gym_roots = [args.refresh_ray_aiohttp_from, *(root for root in roots if root.name == "gym_venvs")]
        refresh_included_packages(
            args.refresh_ray_aiohttp_from,
            "aiohttp",
            ray_targets([*gym_roots, *CACHE_ROOTS]),
        )
    if args.bundles_only:
        return
    # Include the caches that supply symlinked RL and Gym environments.
    roots.extend(CACHE_ROOTS)
    rebuilt: dict[str, Path] = {}
    collected_sdists: set[str] = set()
    collected_binaries: set[bytes] = set()
    with tempfile.TemporaryDirectory(prefix="wandb-security-") as temporary:
        for root in roots:
            if not root.exists():
                continue
            for metadata in root.rglob("wandb-*.dist-info/METADATA"):
                distribution = importlib.metadata.PathDistribution(metadata.parent)
                binary = metadata.parent.parent / "wandb/bin/wandb-core"
                if not binary.is_file():
                    continue
                version = distribution.version
                if has_patched_go(binary):
                    if source_collection_enabled():
                        if version not in collected_sdists:
                            download_sdist(version, Path(temporary))
                            collected_sdists.add(version)
                        digest = hashlib.sha256(binary.read_bytes()).digest()
                        if digest not in collected_binaries:
                            collect_go_sources(binary)
                            collected_binaries.add(digest)
                    continue
                if version not in rebuilt:
                    rebuilt[version] = rebuild_wandb(version, Path(temporary))
                replace_binary(binary, rebuilt[version], metadata.parent / "RECORD")
                print(f"Rebuilt wandb {version}: {binary}", flush=True)

    # Upgrades used copy mode above, so old CA wheels should have no remaining consumers.
    # Remove only these obsolete archives, preserving all unrelated RL cache entries.
    links = [path for root in environment_roots if root.exists() for path in root.rglob("*") if path.is_symlink()]
    for cache in CACHE_ROOTS:
        archive_root = cache / "archive-v0"
        if not archive_root.exists():
            continue
        for metadata in list(archive_root.glob("*/*.dist-info/METADATA")):
            distribution = importlib.metadata.PathDistribution(metadata.parent)
            name = distribution.metadata["Name"].lower()
            if name not in FIXED_PACKAGES:
                continue
            if distribution.version == FIXED_PACKAGES[name]:
                continue
            archive = metadata.parent.parent
            if any(link.resolve().is_relative_to(archive) for link in links):
                raise RuntimeError(f"An environment still references obsolete {name}: {archive}")
            for index in cache.glob("wheels-v*"):
                for link in index.rglob("*"):
                    if link.is_symlink() and link.resolve().is_relative_to(archive):
                        link.unlink()
            shutil.rmtree(archive)

    for cache in CACHE_ROOTS:
        prune_cache_files(cache)


if __name__ == "__main__":
    main()
