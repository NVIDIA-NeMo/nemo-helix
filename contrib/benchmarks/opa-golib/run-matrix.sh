#!/usr/bin/env bash
# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

# Run from the repo root on Linux. OUT must be new so historical runs stay intact.
set -euo pipefail
out=${1:?usage: run-matrix.sh NEW-OUTPUT-DIRECTORY}
mkdir "$out"
here=$(dirname "$0")
for minor in 12 13 14; do
    env_path="$PWD/.cache/go-opa/py$minor"
    UV_PROJECT_ENVIRONMENT="$env_path" uv sync --frozen --no-dev --package nhx-auth --python "3.$minor"
    uv pip install --python "$env_path/bin/python" --only-binary=:all: 'opa-golib-python-bindings==0.5.0'
done
bash script/build_policy_wasm.sh
for suite in single four bulk; do
    workers=1; samples=100; cpus=${SINGLE_CPU:-1}; extra=()
    case "$suite" in
        four) workers=4; cpus=${FOUR_CPUS:-0-3} ;;
        bulk) samples=33; extra=(--bulk) ;;
    esac
    for replica in 1 2; do
        minors=(12 13 14); backends=(wasmtime go)
        if [[ $replica == 2 ]]; then minors=(14 13 12); backends=(go wasmtime); fi
        for minor in "${minors[@]}"; do
            for backend in "${backends[@]}"; do
                GOMAXPROCS=$workers taskset -c "$cpus" "$PWD/.cache/go-opa/py$minor/bin/python" \
                    "$here/benchmark.py" "$backend" --workers "$workers" --samples "$samples" "${extra[@]}" \
                    > "$out/$suite-$minor-$backend-$replica.json"
            done
        done
    done
done
"$PWD/.cache/go-opa/py12/bin/python" "$here/summarize.py" "$out" > "$out/results.csv"
