---
# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

name: nemo-agent-hardener
description: >
  A security war-game for an agent through NeMo Helix (`nemo agent-hardener`): setting up a machine,
  registering or uploading the agent, the manifest, the benign suite, attack/defend/validate, and the
  hardened image. Installs Agent Hardener's own skills, which hold the full instructions, and hands off to
  them.
triggers:
  - nemo-agent-hardener
  - set up a VM for agent hardener
  - war-game an agent
  - red-team this agent
  - harden the agent
  - agent hardener
  - attack a deployed agent
  - prove the agent survives prompt-injection attempts
  - war-game a LangGraph Dockerfile project
  - war-game validation_failed result
not-for:
  - garak (use for a one-shot garak scan without hardening)
  - guardrails-plugin (use to author guardrails directly, without a war-game)
  - nemo-try-agent (use to chat with a deployed agent)
  - nemo-status (use for a read-only platform dashboard)
compatibility: >
  Needs uv (for `uvx`) and network access to GitHub. The skills it installs cover the rest: NeMo Helix
  from source, Docker, OpenShell and a model key. Not sandbox-safe: a war-game builds images, starts
  containers and makes network calls.
maturity: active
license: Apache-2.0
user-invocable: true
allowed-tools: Bash, Read
metadata:
  author: NeMo Helix Team <nemo-helix@nvidia.com>
---

# NeMo Agent Hardener

The instructions for Agent Hardener live with Agent Hardener itself, in two skills that ship with it:

- **`agent-hardener-setup`**: gets a machine ready, through NeMo Helix or standalone: NeMo Helix from source and
  its services, Docker, OpenShell, the model key, ports, and a green `nemo agent-hardener doctor`. It also
  repairs, upgrades and uninstalls.
- **`agent-hardener`**: runs a war-game on NeMo Helix or standalone. It covers registered Fabric agents and
  your own Dockerfile projects, Studio and the CLI, the benign suite, models, reading the scorecard and adopting
  the hardened image.

This skill only installs those two and hands off. Don't war-game from memory of an older version of this skill.

## 1. Install the Agent Hardener skills

From the root of the project you're working in (the skills are written into it), for the agent you are:

```bash
# Claude Code: writes .claude/skills/
uvx --from "git+https://github.com/NVIDIA-NeMo/agent-hardener@main" agent-hardener skills install
# Codex, Cursor and other agents that read .agents/skills/
uvx --from "git+https://github.com/NVIDIA-NeMo/agent-hardener@main" agent-hardener skills install --target agents
```

- It ends by naming both installed skills: `agent-hardener` and `agent-hardener-setup`. An existing copy is kept;
  add `--force` to replace it with the current version.
- No `uvx`: install uv first (`curl -LsSf https://astral.sh/uv/install.sh | sh`, then a new shell). It doesn't
  touch the Helix checkout or its environment.
- Use the repository, not the PyPI package, for now: Agent Hardener 0.0.19 on PyPI ships only an older
  `agent-hardener` skill, without the Helix war-game or `agent-hardener-setup`.

## 2. Hand off

Load the right skill now and follow it. Newly installed skills may only be picked up in a new session; if
yours doesn't list them, read the installed `SKILL.md` directly
(`.claude/skills/<name>/SKILL.md` or `.agents/skills/<name>/SKILL.md`).

| The user wants | Skill |
| --- | --- |
| a machine set up, `nemo` or `doctor` failing, services or keys not working | `agent-hardener-setup` |
| a war-game on an agent, Studio or CLI, models, results, a `validation_failed` or other run failure | `agent-hardener` |

Don't know yet? Check `nemo agent-hardener doctor` from the Helix checkout: if it isn't green, start with
`agent-hardener-setup`, which offers the war-game at the end.
