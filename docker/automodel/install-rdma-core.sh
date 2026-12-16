#!/usr/bin/env bash
# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0
# Install the rdma-core layout DeepEP's HybridEP uses, as Automodel's docker/Dockerfile does.
#
#   install-rdma-core.sh [EXTRA_APT_PACKAGE...]
#
# HybridEP's multinode build bakes RDMA_CORE_HOME into the extension and, for inter-node jobs,
# JIT-compiles kernels at runtime against $RDMA_CORE_HOME/include and links -lmlx5 -libverbs
# from $RDMA_CORE_HOME/lib. Run this in both the build stage and the published image so the
# paths baked at build time exist at runtime.
set -euo pipefail
export DEBIAN_FRONTEND=noninteractive

: "${RDMA_CORE_HOME:?RDMA_CORE_HOME must be set}"

apt-get update
apt-get install -y --no-install-recommends --allow-change-held-packages rdma-core libibverbs-dev "$@"
apt-get clean
rm -rf /var/lib/apt/lists/*

arch_lib="$(dpkg-architecture -qDEB_HOST_MULTIARCH)"
if [[ ! -f "/usr/lib/${arch_lib}/libmlx5.so" ]]; then
    ln -sf "/usr/lib/${arch_lib}/libmlx5.so.1" "/usr/lib/${arch_lib}/libmlx5.so"
fi
mkdir -p "${RDMA_CORE_HOME}"
ln -sfn /usr/include "${RDMA_CORE_HOME}/include"
ln -sfn "/usr/lib/${arch_lib}" "${RDMA_CORE_HOME}/lib"
