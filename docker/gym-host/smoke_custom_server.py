# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Start a real custom Gym server in the smoke-test image, with a loopback model."""

import json
import os
import shutil
import sys
import threading
import zipfile
from contextlib import chdir
from http.server import HTTPServer
from importlib.metadata import distributions, version
from pathlib import Path
from tempfile import TemporaryDirectory

from model_stub import Handler
from sandboxed_gym.runtime import gym_host_runtime as host


def add_greeting_wheel(environment: Path) -> None:
    """The greeting server imports this wheel at startup. It vendors no Gym dependencies."""
    wheels = environment / "wheels"
    wheels.mkdir()
    with zipfile.ZipFile(wheels / "greeting_extra-1.0-py3-none-any.whl", "w") as wheel:
        wheel.writestr("greeting_extra.py", "def normalize(text): return text.casefold().strip()\n")
        wheel.writestr(
            "greeting_extra-1.0.dist-info/METADATA", "Metadata-Version: 2.1\nName: greeting-extra\nVersion: 1.0\n"
        )
        wheel.writestr(
            "greeting_extra-1.0.dist-info/WHEEL", "Wheel-Version: 1.0\nRoot-Is-Purelib: true\nTag: py3-none-any\n"
        )
        wheel.writestr("greeting_extra-1.0.dist-info/RECORD", "")


def main(server: str) -> None:
    assert os.geteuid() != 0
    work = Path.cwd()
    environment = shutil.copytree("/job/environment", work / "environment")
    if server == "greeting_verifier":
        add_greeting_wheel(environment)
        os.environ[host.ENVIRONMENT_OFFLINE_ENV_KEY] = "true"
    else:
        # A legacy server's stale requirement must lose to the reviewed host pin.
        requirements = environment / "resources_servers" / server / "requirements.txt"
        with requirements.open("a") as file:
            file.write(f"\ndatasets!={version('datasets')}\n")

    with HTTPServer(("127.0.0.1", 0), Handler) as model:
        threading.Thread(target=model.serve_forever, daemon=True).start()
        config = {
            "default_host": "127.0.0.1",
            "skip_venv_if_present": True,
            "uv_pip_set_python": True,
            "uv_venv_dir": os.environ["NEMO_GYM_VENV_DIR"],
            "uv_cache_dir": os.environ["UV_CACHE_DIR"],
            "policy_base_url": f"http://127.0.0.1:{model.server_port}/v1",
            "policy_api_key": "unused",
            "policy_model_name": "dummy-model",
            "simple_agent": {"responses_api_agents": {"simple_agent": {"resources_server": {"name": server}}}},
            host.ENVIRONMENT_COMPONENT_SELECTION_CONFIG_KEY: {
                "agent_instance": "simple_agent",
                "agent_config": "responses_api_agents/simple_agent/configs/simple_agent.yaml",
                "model_config": "responses_api_models/inference_provider/configs/inference_provider.yaml",
                "resources_server_instance": server,
                "resources_server_config": f"resources_servers/{server}/configs/{server}.yaml",
            },
        }
        os.environ.update(
            NHX_GYM_GLOBAL_CONFIG=json.dumps(config),
            NHX_ENVIRONMENT_PATH=str(environment),
            NHX_WORK_PATH=str(work),
            NHX_ENVIRONMENT_PACKAGE_REQUIRED="true",
            NHX_REUSE_IMAGE_GYM_INSTALL="true",
        )
        # The host works this out as it starts; this script calls the bootstrap directly.
        host._GYM_0_7 = host._is_gym_0_7(host._gym_package_dir(sys.path))
        supervisor, _, _ = host.bootstrap_gym_host()
        try:
            venv = work / "gym_venvs" / "resources_servers" / server / ".venv"
            if server == "greeting_verifier":
                assert venv.is_symlink() and venv.resolve() == Path(sys.prefix)
                assert not Path(f"{sys.prefix}.setup.lock").exists()
            else:
                assert not venv.is_symlink()
                metadata = next(venv.glob("lib/python*/site-packages/nemo_gym-*.dist-info/direct_url.json"))
                source = json.loads(metadata.read_text())
                assert source["vcs_info"]["commit_id"] == host.image_gym_revision()
                installed = {dist.name: dist.version for dist in distributions(path=[str(metadata.parent.parent)])}
                for name in ("urllib3", "fsspec", "datasets", "aiohttp"):
                    assert installed[name] == version(name), (name, installed[name], version(name))
            print(f"{server} ready with Gym {host.image_gym_revision()}", flush=True)
        finally:
            supervisor.shutdown()
            model.shutdown()


if __name__ == "__main__":
    with TemporaryDirectory(dir="/tmp") as directory, chdir(directory):
        os.environ["TMPDIR"] = directory
        main(sys.argv[1])
