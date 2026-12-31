<!-- SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved. -->
<!-- SPDX-License-Identifier: Apache-2.0 -->

# Docker Builds

Dockerfiles and Docker build support files live under this directory. The
canonical Buildx Bake file is `docker-bake.hcl`.

Use `docker-api`, `docker-tasks`, `docker-build-tools`, or `docker-gym-host`
to build one CPU image family. The corresponding `-ci` groups add the smoke
stages or the DeepAgents E2E image. `docker-cpu` builds the API, tasks, and
tooling images together. `docker-cpu-ci` also includes Gym host and CI targets.

`docker-gym-0-7-1` builds the Gym task and Gym host images with Gym 0.7.1 instead of the default Gym.
Their tags end in `-gym-0.7.1`.

Examples:

```bash
docker buildx bake --print docker-cpu
docker buildx bake --print nhx-automodel
docker buildx bake --print nhx-unsloth
```

When building a stable release locally, `BAKE_TAG=0.12.0 docker buildx bake
nhx-api-docker` stamps the installed `nemo-helix` package as well as tagging the
image. To keep a SHA or custom image tag, pass `NHX_PACKAGE_VERSION=0.12.0`
separately. Raw Bake does not inspect the checkout's Git tags, and it does not
interpret `local`, SHA, or timestamped RC tags as PyPI versions.
