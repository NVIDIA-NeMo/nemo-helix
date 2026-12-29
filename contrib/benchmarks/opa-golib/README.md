<!-- SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved. -->
<!-- SPDX-License-Identifier: Apache-2.0 -->

# In-process Go OPA vs. the shipped Wasmtime evaluator

This is a benchmark, not a backend selection feature. It evaluates the repository's Rego policies through the [0.5.0 Go OPA Python binding](https://github.com/phi1010/opa-golib-python-bindings/releases/tag/release/v0.5.0-opa1.20.2) (upstream Go OPA **1.20.2**), or through the existing Helix Python evaluator (OPA **1.8.0** WASM / Wasmtime **51.0.0**). No production dependency, configuration, Rust build or service change is needed. The binding is a third-party ctypes wrapper, not an OPA-maintained Python SDK. The two OPA versions are intentional; this is a comparison of available implementations, not Python or FFI overhead in isolation.

## Reproduce

From the repo root on Linux, with `uv`, `taskset`, and the prerequisites for `script/build_policy_wasm.sh`:

```bash
bash contrib/benchmarks/opa-golib/run-matrix.sh /tmp/new-opa-results
```

The script creates isolated workspace environments under `.cache/go-opa/` for Python 3.12, 3.13, and 3.14, installs the released wheel on each without changing `uv.lock`, and builds one WASM artifact for the whole matrix. Set `OPA_BIN` if provisioning the repo-pinned OPA executable yourself. Set `SINGLE_CPU` and `FOUR_CPUS` to available logical CPUs on your host. Each fresh process produces one JSON report with inputs and policy fingerprints, runtime versions, sample counts, latency and throughput. `summarize.py` rejects mismatched settings/fingerprints and emits the per-replica CSV.

- **Single worker / four workers:** same allow, deny and 100-workspace batch shape as the [Regorus proposal](https://github.com/NVIDIA-NeMo/nemo-helix/pull/5049). An explicit Viewer on `bench` can GET models, a missing user cannot, and only `bench` appears in the batch. 100 timed calls per workload per worker. Do not rank either backend against that PR's Apple Silicon measurements; Regorus was not run here.
- **Larger fixture:** 1,000 ordinary principals each have ten workspace bindings. Another identity has a genuinely different permission set in each of 1,000 workspaces. Both backends receive the same combined fixture. Shared filters must return the first ten workspaces; distinct filters must return the even-indexed workspaces in order. Also exercises 16 aliases, delegated actor/subject requirements, direct wildcard GET and an 11-call scalar mix (health, service, admin, four permitted, two denied, one permission and one role check). 33 timed calls per workload, one worker.
- **Method:** for each suite, cross Python minors in forward then reverse order; run Wasmtime→Go, then Go→Wasmtime for each minor. Two fresh processes per backend/minor/suite, ten warmups per worker per workload. Measure in-process evaluation only; check the entire expected output after every call. Throughput uses concurrent wall time rather than the sum of worker latencies. Single-worker processes use one logical CPU with `GOMAXPROCS=1`; four-worker processes use four CPUs with `GOMAXPROCS=4`.
- **Concurrency and refresh:** Wasmtime uses the stock thread-local runtimes. All Go workers share one engine; the binding serializes evaluations on that engine. The harness never mutates its graph during a run. `add_data` merges; any production integration must replace a complete generation and retire old handles safely after concurrent readers finish. This harness does not implement that lifecycle or an equivalent hard fuel/memory quota.

## Measurements

The published wheel installed and evaluated the policies on all three supported Python minors. On this host the Go binding was slower than Wasmtime for the mixed and batch workloads on **every** minor. The simpler delegated permission query was competitive. Four workers did not close the batch throughput gap with one shared Go engine.

Linux x86-64, Intel Xeon 6975P-C; CPython 3.12.3, 3.13.15, and 3.14.3. Policy/data sources from `f90c43004`. Each cell is **Wasmtime / Go binding**, mean milliseconds per completed call across both equal-sized replicas. Inputs and expected full results were checked for all **21,168 timed calls** in 36 processes.

| Workload | Python 3.12 | Python 3.13 | Python 3.14 |
|---|---:|---:|---:|
| Allow | 1.08 / 3.44 | 1.09 / 3.35 | 1.14 / 3.55 |
| Deny | 1.10 / 3.31 | 1.06 / 3.25 | 1.02 / 3.34 |
| 100-workspace batch | 1.14 / 7.17 | 1.11 / 7.19 | 1.06 / 7.33 |
| Mixed scalar, larger fixture | 0.96 / 2.60 | 1.09 / 2.31 | 0.88 / 2.52 |
| 1,000 workspaces, repeated grants | 5.22 / 60.32 | 5.23 / 60.56 | 5.24 / 60.62 |
| 1,000 workspaces, distinct grants | 7.39 / 112.92 | 7.54 / 105.02 | 7.42 / 109.66 |
| Delegated scalar | 0.60 / 0.31 | 0.58 / 0.58 | 0.60 / 0.49 |
| 16 actor aliases | 0.58 / 0.72 | 0.62 / 0.57 | 0.56 / 0.48 |

With **four workers**, the Go binding averaged **188 / 187 / 188 batch requests/s** on Python 3.12 / 3.13 / 3.14, respectively. Wasmtime averaged **1,011 / 1,282 / 1,249 requests/s**. These are means of the two per-process throughputs for the 100-workspace batch, not individual worker rates.

See [results.csv](results.csv) for individual replicas. These short runs neither establish a production SLO nor isolate Python-version effects from host noise. They do not measure HTTP, startup, refresh under load, memory bounds, or platform-wide compatibility. The benchmark checks its explicitly listed decisions; it does not certify unrestricted drop-in parity for every Rego program.
