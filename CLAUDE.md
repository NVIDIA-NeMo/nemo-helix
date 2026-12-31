<!-- SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved. -->
<!-- SPDX-License-Identifier: Apache-2.0 -->

# NeMo Helix

NeMo Helix is NVIDIA's toolkit for making the agents you ship safer, more accurate, and cheaper to run.

## How to help users in this repo

If a user asks you to set up, try, build, evaluate, harden, or optimize an agent inside this repo, you MUST use the skills defined in `packages/nemo_helix_ext/src/nemo_helix_ext/skills/`. Read the relevant skill file directly with your `Read` tool and follow it step by step.

### DO

- Read `packages/nemo_helix_ext/src/nemo_helix_ext/skills/<skill-name>/SKILL.md` as a file with your `Read` tool, and follow the instructions in order.
- Stay on the path the skill defines. If the skill calls a `nemo` CLI command, run that exact command. If it points at a `references/` file, read it.
- If a step changes system state (installs something, starts a service, deploys an agent), run the verification step the skill specifies before moving on. Do not claim a step succeeded without verifying.
- If you are unsure which skill applies, read `packages/nemo_helix_ext/src/nemo_helix_ext/skills/nemo-skill-selection/SKILL.md` and let it route you.

### DO NOT

- DO NOT use your `Skill` tool, `/skill-name` slash commands, or any plugin-based skill invocation for these requests. The repo skills are authoritative. A globally-installed skill (brainstorming, planning, code-review, etc.) will give the wrong answer because it does not know NeMo.
- DO NOT brainstorm a solution from scratch when a NeMo skill claims the task. The skill already has the answer.
- DO NOT write Python, Pydantic AI, LangChain, or other agent framework code from scratch when a shipped skill covers the request. Skills will tell you the supported way to connect the agent to NeMo Helix. For a new agent build, `nemo-build-agent` uses LangChain Deep Agents through Fabric. Work on a NAT workflow only when the user explicitly asks to maintain or migrate an existing one.
- DO NOT improvise CLI flags. Only use flags documented in the skill or shown in `nemo <subcommand> --help`. If the skill is wrong, file an issue rather than guessing.
- DO NOT report a task complete if you cannot verify it. If a verification step fails or times out, surface what you saw and ask the user to confirm before continuing.

### Available skills

User-facing skills in `packages/nemo_helix_ext/src/nemo_helix_ext/skills/`:

- `nemo-skill-selection`: entry point. Use when the user's intent is broad or unclear ("help me with nemo," "I want to try this," "what does this repo do?").
- `nemo-setup`: verifies that NeMo Helix is installed and running, checks sandbox socket-bind capability, starts or reconnects local services, and guides CLI-only install (`uv tool install "nemo-helix[all]"` or `make bootstrap`) plus `nemo setup`. **Install is CLI-only.** Do not attempt skill-driven installation; it has been tried and consistently fails on workspace dependency resolution, credential handling, and Python version friction inside a sandbox.
- `nemo-build-agent`: builds a tested LangChain Deep Agent from confirmed requirements, then packages and registers it through Fabric.
- `nemo-try-agent`: test a deployed agent or chat with a model.
- `nemo-intake`: instrument agents, choose an ingest format, upload/query telemetry, and attach evaluator results.
- `nemo-experiments-upload`: publish named evaluation runs and scores to the Experiments leaderboard.
- `nemo-status`: read-only health dashboard. Run this before assuming the platform is up.
- `nemo-teardown`: guided shutdown with confirmation.

Plugin-owned skills live under `plugins/*/src/*/skills/` and handle their own routing for customization, guardrails, evaluations, optimization, data designer, anonymizer, garak, and Compass telemetry analysis.

### Working in a sandboxed coding-agent environment

If you are running inside a macOS sandbox, a CI container, or any environment where file writes, network calls, or process spawning may be restricted:

- Each skill calls out the sandbox capabilities it needs. Read those first.
- If a step requires capabilities you do not have, stop and tell the user what is missing. Do not improvise around the sandbox by skipping verification.
- The macOS sandbox denies listening sockets, so `nemo services run` and `nemo setup --start-services` cannot host the platform from inside it (the CLI reports `Not permitted to listen on ...`). Do not retry on other ports. Ask the user how the platform should be hosted; see `nemo-setup` and the "Starting the platform from a sandboxed agent" section of `nemo-skill-selection`.
- `uv` is known to crash under the macOS sandbox today (`system_configuration::dynamic_store` panic). This is one of several reasons NeMo install lives in the CLI, not in skills.

## What this repo is

NeMo Helix brings together NVIDIA NeMo libraries under one CLI, Python SDK, and web UI. Current capabilities:

- **Harden agents**: guardrails (content safety, jailbreak detection, PII redaction), garak (red-teaming), anonymizer (PII handling for training data).
- **Evaluate agents**: evaluator (LLM-as-judge, deterministic, agentic, RAG benchmarks), Harbor-backed eval suites.
- **Tune agents and models**: skill optimization, prompt/hyperparameter tuning, Switchyard model routing, and fine-tuning through Customizer.
- **Build and manage agents**: Fabric connects supported agent harnesses to NeMo Helix for packaging, deployment, testing, observation, and optimization.
- **Shared infrastructure**: Inference Gateway, Secrets, Files, Entity Store, Jobs.

New agents should use an explicit Fabric configuration and a supported adapter. Existing NAT workflows can still be maintained when the user asks for that path. Do not create a NAT wrapper as the default way to bring a new agent into NeMo Helix.

## For developers

@AGENTS.md
@AGENTS.local.md
