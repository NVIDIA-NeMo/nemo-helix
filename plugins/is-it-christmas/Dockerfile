# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

FROM rust:1.90-bookworm@sha256:3914072ca0c3b8aad871db9169a651ccfce30cf58303e5d6f2db16d1d8a7e58f AS build
WORKDIR /src
COPY backend/Cargo.toml backend/Cargo.lock ./
COPY backend/assets assets
COPY backend/src src
RUN cargo build --locked --release

FROM debian:bookworm-slim@sha256:e67eeead736ff7bbe258ef088bff683635c561b1fcfefad0806c1df4ab49ce0e
COPY --from=build /src/target/release/is-it-christmas /usr/local/bin/is-it-christmas
WORKDIR /opt/plugin/ui
COPY --chmod=0444 dist/index.js dist/plugin.manifest.json /opt/plugin/ui/
ENV LISTEN_HOST=0.0.0.0 BUNDLE_DIR=/opt/plugin/ui
EXPOSE 6010
USER 65532:65532
ENTRYPOINT ["/usr/local/bin/is-it-christmas", "--require-gateway-token"]
