# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Print the RL driver's FastAPI constraint from the Helix uv.lock."""

import argparse
import tomllib
from pathlib import Path


def fastapi_version(lock_path: Path) -> str:
    with lock_path.open("rb") as lock:
        packages = tomllib.load(lock)["package"]
    versions = [package["version"] for package in packages if package["name"] == "fastapi"]
    if len(versions) != 1 or not isinstance(versions[0], str):
        raise ValueError(f"Expected one FastAPI version in {lock_path}, found {versions!r}")
    return versions[0]


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("lock_path", type=Path, help="Path to the Helix uv.lock")
    print(f"fastapi=={fastapi_version(parser.parse_args().lock_path)}")
