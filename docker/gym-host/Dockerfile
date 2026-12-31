# syntax=docker/dockerfile:1
# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

# Sandboxed Gym host runtime for Evaluator agent-evaluation jobs.
#
ARG NHX_PYTHON_BASE=nhx-python-base
ARG NHX_PYTHON_IMAGE=python:3.13.18-slim-trixie

FROM ${NHX_PYTHON_BASE} AS builder

# The folder in docker/locks that pins the Gym to install.
ARG GYM_LOCK=nhx-gym-host
# Copy the host's standalone dependency manifest and lockfile.
COPY docker/locks/${GYM_LOCK} /app/docker/locks/nhx-gym-host

# Gym installs the parent's exact PEP 610 Git reference in external server venvs.
# Give it a local origin that also works with a fresh, unprivileged uv cache.
RUN python - <<'PY'
import subprocess
import tomllib
from pathlib import Path

project = tomllib.loads(Path("/app/docker/locks/nhx-gym-host/pyproject.toml").read_text())
gym = project["tool"]["uv"]["sources"]["nemo-gym"]
subprocess.run(["git", "init", "--bare", "--initial-branch=pinned", "/opt/gym.git"], check=True)
subprocess.run(
    ["git", "-C", "/opt/gym.git", "fetch", "--depth=1", "--no-tags", gym["git"], f"{gym['rev']}:refs/heads/pinned"],
    check=True,
)
PY

# Copy local sources used by the standalone lock, including build-system requirements.
COPY packages/nhx_build_tools /app/packages/nhx_build_tools

# Copy the complete package inputs at the path used by the lock's local source.
COPY packages/sandboxed_gym/pyproject.toml /app/packages/sandboxed_gym/pyproject.toml
COPY packages/sandboxed_gym/README.md /app/packages/sandboxed_gym/README.md
COPY packages/sandboxed_gym/src /app/packages/sandboxed_gym/src

RUN --mount=type=cache,target=/root/.cache/uv \
    UV_CACHE_DIR=/root/.cache/uv \
    UV_LINK_MODE=copy \
    UV_PROJECT_ENVIRONMENT=/opt/gym-host-venv \
    uv sync \
        --project /app/docker/locks/nhx-gym-host \
        --locked \
        --no-dev \
        --no-install-project \
        --no-install-package nemo-gym \
        --no-editable && \
    uv pip install --python /opt/gym-host-venv/bin/python --no-deps \
        "nemo-gym @ git+file:///opt/gym.git@$(git -C /opt/gym.git rev-parse HEAD)"

# Gym forwards provider distributions to every component by their PEP 610
# source. A reference to /app/packages would require private build hooks
# in each component and point outside the final image. Supply a wheel.
RUN --mount=type=cache,target=/root/.cache/uv \
    uv build --wheel --out-dir /tmp/build-hooks /app/packages/nhx_build_tools && \
    uv build --wheel --find-links /tmp/build-hooks --out-dir /opt/gym-wheels /app/packages/sandboxed_gym && \
    uv pip install --python /opt/gym-host-venv/bin/python --no-deps --no-index --reinstall \
        /opt/gym-wheels/nemo_sandboxed_gym-*.whl

# The lock enforces the cryptography floor. Verify the installed version as
# well so the old post-sync override cannot downgrade a newer locked build.
RUN /opt/gym-host-venv/bin/python -I - <<'PY'
from importlib.metadata import version
from packaging.version import Version
if Version(version("cryptography")) < Version("50.0.0"):
    raise SystemExit("Gym host requires cryptography >= 50.0.0")
PY

# Apply the host lock's reviewed pins when Gym provisions component venvs,
# including any created at runtime. Older Datasets releases cap fsspec below
# the fixed version, so inherit its compatible locked version as well.
RUN /opt/gym-host-venv/bin/python -c \
    'from importlib.metadata import version; from pathlib import Path; Path("/opt/gym-host-overrides.txt").write_text("".join(f"{name}=={version(name)}\n" for name in ("urllib3", "fsspec", "datasets", "aiohttp")))'

# Gym provisions managed components from their own locks.
# Build the per-server venvs now rather than on first run. Gym creates one venv per agent, model and
# resources server the config selects, which is ~3 GB and several minutes -- paid once here instead
# of on every container start.
ENV PATH="/opt/gym-host-venv/bin:$PATH" \
    NEMO_GYM_VENV_DIR=/opt/gym_venvs \
    UV_OVERRIDE=/opt/gym-host-overrides.txt \
    UV_CACHE_DIR=/home/ubuntu/.cache/uv
RUN mkdir -p "${NEMO_GYM_VENV_DIR}" "${UV_CACHE_DIR}"
# Both models are named policy_model, so resolve their configurations separately.
RUN set -eu; \
    prefetch() { \
      UV_LINK_MODE=copy gym env prefetch "$@" \
        "++policy_base_url=http://127.0.0.1:9/v1" "++policy_api_key=unused" "++policy_model_name=unused" \
        "++uv_venv_dir=${NEMO_GYM_VENV_DIR}" "++uv_cache_dir=${UV_CACHE_DIR}"; \
    }; \
    prefetch "+config_paths=[responses_api_agents/simple_agent/configs/simple_agent.yaml,responses_api_models/inference_provider/configs/inference_provider.yaml,resources_servers/mcqa/configs/mcqa.yaml,environment_servers/legacy_agent/configs/legacy_agent.yaml]" \
      "++simple_agent.responses_api_agents.simple_agent.resources_server.name=mcqa" \
      "++legacy_agent_environment_server.environment_servers.legacy_agent.agent_server.name=simple_agent"; \
    prefetch "+config_paths=[responses_api_agents/codex_agent/configs/codex_agent.yaml,responses_api_models/openai_model/configs/openai_model.yaml,environment_servers/single_agent_turn_legacy/configs/single_agent_turn_legacy.yaml,resources_servers/mcqa/configs/mcqa.yaml]" \
      "++openai_api_key=unused" \
      "++codex_agent.responses_api_agents.codex_agent.resources_server.type=resources_servers" \
      "++codex_agent.responses_api_agents.codex_agent.resources_server.name=mcqa" \
      "++single_agent_turn_legacy.environment_servers.single_agent_turn_legacy.agent_server.name=codex_agent" \
      "++single_agent_turn_legacy.environment_servers.single_agent_turn_legacy.resources_server.name=mcqa"; \
    uv cache clean mlflow ray

# Full MLflow carries gateway server CVEs, while this image only needs Gym's client-side imports.
# Prefetched Gym venvs live at ${NEMO_GYM_VENV_DIR}/<kind>/<server>/.venv, not one directory deep.
RUN find /opt/gym-host-venv "${NEMO_GYM_VENV_DIR}" \
      \( -type f -o -type l \) -path '*/bin/python' \
    | while IFS= read -r py; do \
        uv pip uninstall --python "${py}" mlflow || true; \
      done \
    && find "${UV_CACHE_DIR}" -path '*/archive-v0/*/mlflow-*.dist-info' -prune \
      -exec sh -c 'for path; do rm -rf "$(dirname "${path}")"; done' sh {} + \
    && test -z "$(find /opt/gym-host-venv "${NEMO_GYM_VENV_DIR}" "${UV_CACHE_DIR}" \
      -path '*/mlflow-*.dist-info/METADATA' -print -quit)"

# Ray's bundled Java jars carry httpcore5 CVEs and are only needed for JVM workers.
RUN find /opt/gym-host-venv "${NEMO_GYM_VENV_DIR}" "${UV_CACHE_DIR}" \
      -path '*/ray/jars' -prune -exec rm -rf {} + \
    && test -z "$(find /opt/gym-host-venv "${NEMO_GYM_VENV_DIR}" "${UV_CACHE_DIR}" \
      -path '*/ray/jars/*' -print -quit)"

ARG NHX_COLLECT_SOURCES=0
ENV NHX_COLLECT_SOURCES=${NHX_COLLECT_SOURCES}
# Update each installed Python environment and rebuild embedded Go TLS clients.
RUN --mount=from=golang:1.27.4,source=/usr/local/go,target=/usr/local/go,readonly \
    --mount=type=cache,target=/root/.cache/go-build \
    --mount=type=bind,source=docker/scripts/update-python-trust.py,target=/tmp/update-python-trust.py,readonly \
    --mount=type=bind,source=docker/scripts/collect-go-module-sources.py,target=/tmp/collect-go-module-sources.py,readonly \
    set -eu; \
    mkdir -p /usr/share/nemo-helix/source-distributions/rebuilt-wandb; \
    set --; \
    if [ -n "$(find /opt/gym-host-venv "${NEMO_GYM_VENV_DIR}" "${UV_CACHE_DIR}" -path '*/ray/_private/runtime_env/agent/thirdparty_files/aiohttp-*.dist-info' -print -quit)" ]; then \
        set -- --refresh-ray-aiohttp-from /opt/gym-host-venv; \
    fi; \
    GOTOOLCHAIN=local GOROOT=/usr/local/go python3 /tmp/update-python-trust.py "$@"

FROM ${NHX_PYTHON_IMAGE} AS runtime-base

RUN apt-get update \
    && apt-get install -y --no-install-recommends git curl ca-certificates \
    && rm -rf /var/lib/apt/lists/* && \
    dpkg --compare-versions "$(dpkg-query -W -f='${Version}' ca-certificates)" ge "20250419+deb13u1"

# Copy uv because Gym uses it to launch component environments.
COPY --from=builder /bin/uv /bin/uv
COPY --from=builder /usr/local/bin/uv /usr/local/bin/uv
RUN --mount=type=bind,source=docker/scripts/update-python-trust.py,target=/tmp/update-python-trust.py,readonly \
    python3 /tmp/update-python-trust.py --root /usr/local --bundles-only
# Copy the locked host Python environment; this supplies Gym and sandboxed_gym.
COPY --from=builder /opt/gym.git /opt/gym.git
# Git checks ownership even when fetching from a read-only, root-owned repository.
RUN git config --system --add safe.directory /opt/gym.git
COPY --from=builder /usr/share/nemo-helix/source-distributions/rebuilt-wandb/ /usr/share/nemo-helix/source-distributions/rebuilt-wandb/
COPY --from=builder /opt/gym-host-venv /opt/gym-host-venv
COPY --from=builder /opt/gym-wheels /opt/gym-wheels
COPY --from=builder /opt/gym-host-overrides.txt /opt/gym-host-overrides.txt
# Copy Gym's prebuilt per-component environments to avoid runtime installation.
COPY --from=builder /opt/gym_venvs /opt/gym_venvs

ENV PATH="/opt/gym-host-venv/bin:$PATH" \
    VIRTUAL_ENV=/opt/gym-host-venv \
    PYTHONUNBUFFERED=1 \
    NEMO_GYM_VENV_DIR=/opt/gym_venvs \
    UV_OVERRIDE=/opt/gym-host-overrides.txt \
    UV_CACHE_DIR=/home/ubuntu/.cache/uv \
    NHX_RUNTIME_HTTP_PORT=8080
# Gym passes explicit --overrides for Ray, which supersedes UV_OVERRIDE.
# Have the host append the same pins to Gym's resolved parent constraints.
ENV NHX_GYM_HOST_OVERRIDES=${UV_OVERRIDE}

# Check the final environments after dependency removal, in both published variants.
# The runtime imports Gym lazily, so importing gym_host_runtime alone misses API drift.
RUN --network=none python -I - <<'PY'
import ray
from nemo_gym.cli.env import RunHelper
from nemo_gym.global_config import GlobalConfigDictParserConfig, get_global_config_dict
from nemo_gym.rollout_collection import RolloutCollectionHelper
from nemo_gym.server_utils import BaseServerConfig, HEAD_SERVER_KEY_NAME
from sandboxed_gym.runtime import gym_host_runtime
if not gym_host_runtime.image_gym_revision():
    raise SystemExit("Missing Gym commit provenance")
# A successful import check certifies this image venv for wheels-v1 component reuse.
from pathlib import Path
import sys
try:
    from nemo_gym.utils.venv_setup import SETUP_COMPLETE_MARKER
except ModuleNotFoundError:  # Gym 0.7
    from nemo_gym.cli._venv_setup import SETUP_COMPLETE_MARKER
(Path(sys.prefix) / SETUP_COMPLETE_MARKER).touch()
PY
RUN --network=none set -eu; \
    for component in responses_api_agents/simple_agent responses_api_models/inference_provider \
        resources_servers/mcqa environment_servers/legacy_agent responses_api_agents/codex_agent \
        responses_api_models/openai_model environment_servers/single_agent_turn_legacy; do \
      venv="${NEMO_GYM_VENV_DIR}/${component}/.venv"; \
      test -f "${venv}/bin/activate"; \
      "${venv}/bin/python" -I -c \
        'import sys; from importlib import import_module; import_module(sys.argv[1].replace("/", ".") + ".app")' \
        "${component}"; \
    done

# The packaged resource server uses the host installation. Codex reconnects
# in its own venv, where Gym inherits the provider wheel during prefetch. Gym 0.7
# doesn't pass the wheel on, and its Codex agent doesn't use sandboxes.
RUN --network=none set -eu; \
    set -- /opt/gym-host-venv/bin/python; \
    gym_0_7="$(python -I -c 'from pathlib import Path; import nemo_gym; from sandboxed_gym.runtime.gym_host_runtime import _is_gym_0_7; print(_is_gym_0_7(str(Path(nemo_gym.__file__).parent)))')"; \
    if [ "${gym_0_7}" != True ]; then \
        set -- "$@" "${NEMO_GYM_VENV_DIR}/responses_api_agents/codex_agent/.venv/bin/python"; \
    fi; \
    for py in "$@"; do \
        "${py}" -I -c 'from nemo_gym.sandbox.providers.registry import get_provider_class; get_provider_class("helix_broker")'; \
    done

# Create the mount points used by the OpenSandbox provider.
RUN mkdir -p /job/environment /job/work
WORKDIR /job/work

EXPOSE 8080
# Isolated, so the working directory (the job's workspace) is not on the import path.
CMD ["python", "-I", "-u", "-m", "sandboxed_gym.runtime.gym_host_runtime"]

FROM runtime-base AS runtime
# Copy the matching uv cache used by those component environments. In its own stage so the `podman`
# variant can take it from the builder already owned by its unprivileged user, rather than copying
# this layer again to change the owner.
COPY --from=builder /home/ubuntu/.cache/uv /home/ubuntu/.cache/uv

# Docker CLI and Compose for the `podman` variant. They talk to Podman's Docker-compatible API.
FROM docker.io/library/docker:27.5.1-cli AS docker-cli

# Sandboxed Gym host whose resource servers can run `docker` and `docker compose`. Opt-in: an operator
# points `sandbox_runtime_image` at it and enables OpenSandbox's `bootstrap.execd.isolation` extension.
# The runtime refuses the setup outside a Kata VM, runs `rootless-podman-up` as root, then drops to
# docker-user, so nothing the Gym servers run keeps root or SYS_ADMIN.
FROM runtime-base AS podman
RUN apt-get update \
    && apt-get install -y --no-install-recommends \
        podman passt uidmap aardvark-dns catatonit nftables e2fsprogs \
    && rm -rf /var/lib/apt/lists/* \
    && useradd --create-home --uid 1000 --user-group docker-user \
    && (grep -q '^docker-user:' /etc/subuid || echo 'docker-user:100000:65536' >> /etc/subuid) \
    && (grep -q '^docker-user:' /etc/subgid || echo 'docker-user:100000:65536' >> /etc/subgid) \
    # Kata's virtio-fs root filesystem can't carry file capabilities, so the uid/gid map helpers
    # need the setuid bit. They are the only setuid binaries left: the rest go, because the sandbox's
    # capability bounding set still holds SYS_ADMIN for a setuid-root program to pick up.
    && find / -xdev -perm -4000 -type f ! -path /usr/bin/newuidmap ! -path /usr/bin/newgidmap \
        -exec chmod u-s {} + \
    && chmod u+s /usr/bin/newuidmap /usr/bin/newgidmap \
    # Gym creates a venv per component under /opt/gym_venvs/<kind>/<server> when the image has none
    # baked for it. Only the directories are handed over; the baked venvs stay read-only.
    && find /opt/gym_venvs -maxdepth 1 -type d -exec chown docker-user:docker-user {} +
# Offline server venv builds write to the uv cache, and the Gym servers run as docker-user.
COPY --from=builder --chown=docker-user:docker-user /home/ubuntu/.cache/uv /home/ubuntu/.cache/uv
COPY --from=docker-cli /usr/local/bin/docker /usr/local/bin/docker
COPY --from=docker-cli /usr/local/libexec/docker/cli-plugins/docker-compose \
    /usr/local/libexec/docker/cli-plugins/docker-compose
# Compose v2 also runs standalone when called as docker-compose, the name many scripts and agents use.
RUN ln -s /usr/local/libexec/docker/cli-plugins/docker-compose /usr/local/bin/docker-compose
COPY docker/gym-host/podman/containers.conf /etc/containers/containers.conf
COPY --chown=docker-user:docker-user docker/gym-host/podman/storage.conf \
    /home/docker-user/.config/containers/storage.conf
COPY docker/gym-host/podman/rootless-podman-up /usr/local/libexec/nhx/rootless-podman-up
ENV NHX_GYM_HOST_CONTAINER_ENGINE=rootless-podman \
    DOCKER_HOST=unix:///run/user/1000/podman/podman.sock

FROM podman AS podman-smoke-test
RUN podman --version && docker --version && docker compose version && docker-compose version \
    && test -u /usr/bin/newuidmap && test -u /usr/bin/newgidmap \
    && test -z "$(find / -xdev -perm -4000 -type f ! -path /usr/bin/newuidmap ! -path /usr/bin/newgidmap -print -quit)" \
    && grep -q '^docker-user:100000:65536$' /etc/subuid \
    && test "$(stat -c %U /home/ubuntu/.cache/uv)" = docker-user \
    && test -z "$(find /opt/gym_venvs -maxdepth 1 -type d ! -user docker-user -print -quit)" \
    && python -c 'from sandboxed_gym.runtime import container_engine; print(container_engine.ENGINE_ENV)'

FROM runtime AS smoke-test
ARG GYM_SMOKE_ROLLOUTS=smoke_rollouts.py
RUN gym --help >/dev/null \
    && test -z "$(find /opt/gym-host-venv /opt/gym_venvs /home/ubuntu/.cache/uv \
        -path '*/mlflow-*.dist-info/METADATA' -print -quit)" \
    && test -z "$(find /opt/gym-host-venv /opt/gym_venvs /home/ubuntu/.cache/uv \
        -path '*/ray/jars/*' -print -quit)" \
    && python -c \
        'import importlib.metadata as m; import nemo_gym, pydantic, yaml; from sandboxed_gym.runtime import gym_host_runtime; print({"nemo-gym": m.version("nemo-gym"), "nemo-sandboxed-gym": m.version("nemo-sandboxed-gym"), "pydantic": pydantic.__version__, "pyyaml": yaml.__version__, "runtime": gym_host_runtime.__name__})'

# Exercise Gym's setup decisions with a read-only host venv and an empty user cache.
USER 1000:1000
ENV HOME=/tmp
WORKDIR /tmp
RUN --network=none --mount=type=bind,source=docker/gym-host,target=/smoke \
    --mount=type=bind,source=packages/sandboxed_gym/tests/fixtures,target=/fixtures \
    GYM_FIXTURES=/fixtures timeout 120 python "/smoke/${GYM_SMOKE_ROLLOUTS}"
RUN --network=none --mount=type=bind,source=docker/gym-host,target=/smoke \
    --mount=type=bind,source=e2e/data/gym_greeting_env,target=/job/environment \
    timeout 120 python /smoke/smoke_custom_server.py greeting_verifier
# Only the public package index and local servers may bypass the closed proxy. Gym 0.7 reaches its
# own head server at 0.0.0.0.
RUN --mount=type=bind,source=docker/gym-host,target=/smoke \
    --mount=type=bind,source=plugins/nemo-evals/examples/finance_gym/environment,target=/job/environment \
    GIT_ALLOW_PROTOCOL=file HTTPS_PROXY=http://127.0.0.1:9 HTTP_PROXY=http://127.0.0.1:9 \
    NO_PROXY=pypi.org,files.pythonhosted.org,127.0.0.1,0.0.0.0 \
    timeout 600 python /smoke/smoke_custom_server.py finance_qa

FROM runtime
