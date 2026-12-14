# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

# Build with the repository root as context and the UI already built. Only the
# public typed SDK, its filesets dependency and the adapter run in the workload.
FROM ghcr.io/astral-sh/uv:0.13.4@sha256:9f130421e930bfbdc563c00740466603f8723158e90297d07957c2294640262b AS uv
FROM python:3.13-slim-bookworm@sha256:f0fa218d5b06f9b9235024fa061cde2cb141f726de52134471053d2d9b5324a3 AS python
FROM python AS build
COPY --from=uv /uv /usr/local/bin/uv
WORKDIR /src/plugins/phoenix-traces/backend
COPY packages/filesets/pyproject.toml /src/packages/filesets/pyproject.toml
COPY packages/nemo_helix_plugin/pyproject.toml /src/packages/nemo_helix_plugin/pyproject.toml
COPY plugins/phoenix-traces/backend/pyproject.toml plugins/phoenix-traces/backend/uv.lock ./
RUN UV_PROJECT_ENVIRONMENT=/opt/venv uv sync --frozen --no-dev --no-install-local --python /usr/local/bin/python

FROM python
WORKDIR /opt/phoenix
COPY --from=build /opt/venv /opt/venv
COPY packages/filesets/src/ packages/nemo_helix_plugin/src/ plugins/phoenix-traces/backend/src/ ./src/
COPY plugins/phoenix-traces/dist/index.js plugins/phoenix-traces/dist/plugin.manifest.json ./ui/
RUN chmod -R a+rX src ui
ENV PYTHONPATH=/opt/phoenix/src PHOENIX_BUNDLE_DIR=/opt/phoenix/ui PYTHONDONTWRITEBYTECODE=1
USER 65532:65532
EXPOSE 6007
ENTRYPOINT ["/opt/venv/bin/python", "-m", "nemo_phoenix_traces", "--managed", "--host", "0.0.0.0", "--port", "6007"]
