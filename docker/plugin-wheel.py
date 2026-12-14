# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Fixed entrypoint of the isolated Helix plugin wheel runtime (not the gateway)."""

import hashlib
import os
import subprocess
import sys
from importlib.metadata import distributions
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import urlsplit

import httpx
import uvicorn
from packaging.utils import parse_wheel_filename

MAX_BYTES = 64 * 1024 * 1024


def main() -> None:
    url = os.environ["NHX_PLUGIN_WHEEL_URL"]
    sha256 = os.environ["NHX_PLUGIN_WHEEL_SHA256"]
    port = int(os.environ["NHX_PLUGIN_PORT"])
    filename = Path(urlsplit(url).path).name
    parse_wheel_filename(filename)
    with TemporaryDirectory() as directory:
        wheel = Path(directory) / filename
        target = Path(directory) / "site"
        digest = hashlib.sha256()
        with httpx.Client(trust_env=False, timeout=30) as client, client.stream("GET", url) as response:
            response.raise_for_status()
            with wheel.open("xb") as out:
                for chunk in response.iter_bytes(65536):
                    if out.tell() + len(chunk) > MAX_BYTES:
                        raise ValueError("Plugin wheel exceeds 64 MiB")
                    digest.update(chunk)
                    out.write(chunk)
        if digest.hexdigest() != sha256:
            raise ValueError("Plugin wheel failed SHA-256 verification")
        subprocess.run(
            [
                "/usr/local/bin/uv",
                "--no-config",
                "--offline",
                "--no-cache",
                "pip",
                "install",
                "--no-index",
                "--no-deps",
                "--python",
                sys.executable,
                "--target",
                str(target),
                str(wheel),
            ],
            check=True,
        )
        entries = [
            ep
            for dist in distributions(path=[str(target)])
            for ep in dist.entry_points
            if ep.group == "nhx.community.api" and ep.name == "app"
        ]
        if len(entries) != 1:
            raise ValueError("Plugin wheel must publish exactly one nhx.community.api entry named app")
        sys.path.insert(0, str(target))
        uvicorn.run(entries[0].load()(), host="0.0.0.0", port=port, proxy_headers=False)


if __name__ == "__main__":
    main()
