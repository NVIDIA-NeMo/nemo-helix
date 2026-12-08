<!-- SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved. -->
<!-- SPDX-License-Identifier: Apache-2.0 -->

# Contributing

For the release process (version bumps, triggering stable releases, verification), see [RELEASING.md](RELEASING.md).

## Getting Started

### Local Setup

#### Clone the repository

Clone the repository before bootstrapping the local environment.

```bash
git clone <repo-url> nemo-helix
cd nemo-helix
```

#### Developer toolchain

For a complete contributor environment, including Python tooling and TypeScript
dependencies, install [Mise](https://mise.jdx.dev/installing-mise.html) 2026.11.15 or newer,
GNU Make, and a C compiler (Xcode Command Line Tools on macOS or
`build-essential` on Debian/Ubuntu). Run bootstrap from the repository root:

```bash
# macOS with Homebrew
brew install mise make bash

mise trust
gmake bootstrap
```

`make bootstrap` installs the locked tools, syncs Python dependencies, builds
Studio, and opens your shell when run interactively. On Linux, use `make`
for the commands above. The full lint target needs Bash 4 or newer on `PATH`.
Gum is optional and styles the welcome when available.

After bootstrap, run `make install-hooks` once from a durable checkout.
Shell entry does not install Git hooks; see [Git worktrees](#git-worktrees)
for how the shared hook launchers depend on that checkout's Python environment.

Run `mise trust` from the checkout before first use. Trust is local to your
Mise state directory; a new machine, separate clone, or reset state needs a
new grant. Trusting the main checkout also covers its linked worktrees.
Git hooks run noninteractively and require that trust to exist already.

Mise supplies the exact versions in `mise.toml` and `mise.lock`. The
`activate_aggressive` setting keeps pinned tools ahead of inherited host PATH
entries, including in nested commands. Tool installation is explicit.

| Target | What it does |
| --- | --- |
| `make bootstrap-tools` | Installs the complete locked toolchain |
| `make bootstrap-python` | Creates or refreshes the worktree's Python environment |
| `make bootstrap-studio` | Installs web dependencies and builds Studio assets |
| `make install-hooks` | Installs Git hooks after Python bootstrap |
| `make dev-shell` | Prepares and opens your configured shell |

`make clean-python` removes the venv. `make clean` also removes local platform data.

##### Daily use

For daily work in Bash or Zsh, enable Mise in your current shell:

```bash
eval "$(mise activate)"
```

For future sessions, add this command to `~/.bashrc` or `~/.zshrc`.
Keep activation in interactive startup configuration. If your Bash login
profile does not source `~/.bashrc`, add it there too inside an interactive
shell check (`case $- in *i*) ... ;; esac`).

Fish uses `mise activate | source`. To enable it for future sessions,
add this to `~/.config/fish/config.fish`:

```fish
if status is-interactive
    mise activate | source
end
```

The entry hook runs in interactive shells and syncs the worktree's Python environment when needed.
Run `mise run sync-python` after pulling or
switching branches with Python dependency changes. Bash, Zsh, and Fish prompts show
`(NeMo Helix)` while the environment is active. Leaving the checkout restores
the previous environment. Hooks run at shell prompts; dependency-file changes
do not trigger a sync.

Use `make dev-shell` to open an activated Bash, Zsh, or Fish child shell,
with ongoing directory hooks. It loads your normal
interactive startup configuration without modifying it. Use `exit` to leave it, or
`mise deactivate` to disable Mise in the current shell. To provision without
opening a shell, run `make BOOTSTRAP_SHELL=0 bootstrap`.
From an unactivated shell, use `script/uv` for Python or
`mise exec -- pnpm` for web commands. Entry hooks require activation;
`mise exec` and plain `mise en` do not run them.

Some Homebrew installations also activate Mise in noninteractive Fish shells.
The entry hook skips development setup in those shells, including shells
started by SSH `Match exec` rules during Git pushes.

##### Python dependencies

This project uses [uv](https://github.com/astral-sh/uv) for dependency management of the Python environment.

It uses [ruff](https://github.com/astral-sh/ruff) for linting and
[ty](https://github.com/astral-sh/ty) for static typechecking, both enforced by CI.
For configuration details, see [`pyproject.toml`](./pyproject.toml).

Bootstrap supplies the pinned uv. To install only that tool, run:

```sh
mise install --locked uv
```

> **NeMo Helix requires the uv version reported by `make toolchain-versions`.**
> Mise and CI use that exact version; `pyproject.toml` intentionally remains a range.

##### Studio dependencies

If you plan to work on Studio or modify files in `web/`, you'll need Node.js and pnpm installed.

For complete Studio setup instructions, see the [Getting Started section in the Studio README](web/README.md#getting-started).

Run `make bootstrap-studio` to install the pinned Node.js and pnpm. After editing
web dependency manifests, run `pnpm install` from `web/` to update the lockfile
and install dependencies. Use `pnpm install --frozen-lockfile` when the manifests
and lockfile are already synchronized, such as after pulling matching changes.

##### Git worktrees

Keep `mise.toml`, `mise.lock`, and `.miserc.toml` in each branch.
The declared ceiling prevents a nested worktree from loading the enclosing
checkout's Mise configuration. Each checkout uses its own `uv.lock` and
`.venv`. The default tool store is `~/.local/share/mise/installs/`. Installed
tool versions and download caches can be shared, so worktrees can select
different tool versions without reinstalling matching versions.

After creating a worktree from a branch with Mise configuration, run `mise install --locked`
there if it needs tools you have not installed. In an activated Bash, Zsh, or Fish shell,
entering the worktree creates and syncs its Python environment. Use
`make bootstrap-studio` in that worktree when you need Studio assets.
Automatic tool installation is disabled. Update a tool pin with `mise lock`
and install it explicitly. After changing a Python requirement, update
`uv.lock` with the pinned uv, then run `mise run sync-python`.

Git hook launchers are shared between linked worktrees and refer to the
Python interpreter that installed them. Install hooks from a durable checkout
with `make install-hooks` and keep its `.venv` available. A separate clone
has independent hook metadata. The ceiling applies to worktrees that contain
`.miserc.toml`; branches predating the migration follow normal Mise discovery.

The hook sync uses `--inexact` to retain additional locally installed packages.
A fresh worktree can display Mise's missing-venv warning before the entry hook
creates it. Dependency sync failures are reported by the hook. Once corrected,
run `mise run sync-python` to retry.

##### System toolchain alternative

Mise is recommended, but contributors may use an existing toolchain. Install the
versions printed by `make toolchain-versions` and a C compiler, then run:

```bash
make TOOLCHAIN=system bootstrap
```

`make TOOLCHAIN=system dev-shell` also refreshes Python dependencies before
launching the shell, even when `.venv` already exists. These Make paths use
tools from `PATH` without invoking Mise. The Helm, Studio, and toolchain Git
checks still require Mise and their pinned tools.

##### Troubleshooting Mise

Bootstrap checks the minimum Mise version, configuration trust, and that Mise
loaded this checkout's `mise.toml` before installing tools. An untrusted checkout
fails with an instruction to run `mise trust` and retry; bootstrap never grants
trust automatically. If `mise config ls` is empty,
a named tool install can request `latest` instead of the repository pin.
Run `mise doctor` and check ignored configs, `MISE_*` overrides, and the
checkout path. For an outdated Homebrew installation, run `brew update`, then
`brew upgrade mise`. Check `mise --version` and `mise config ls` before retrying;
upgrading alone does not fix configuration-discovery problems.

##### Maintaining toolchain automation

Runnable development tasks live in `.mise/tasks/`; `prepare-dev` depends on
`sync-python`. Make delegates shell launch and Mise verification to `tools/dev/`.
The small hooks in `mise.toml` source `tools/dev/mise-hook.sh` or
`tools/dev/mise-hook.fish`. Keep these hooks sourced in the interactive shell:
running them as tasks or child processes would lose environment, prompt, and
exit-restoration changes.

Docker is not needed for dependency bootstrap. The default local executor
requires it for service startup; see
[Local Docker and Executors](docs/get-started/local-docker-and-executors.mdx).

##### Building the Studio UI for Local Development

`make bootstrap` already installs the web dependencies and builds the
Studio assets needed by the FastAPI service. To rebuild just the Studio bundle:

```bash
make bootstrap-studio
```

The Studio service automatically detects these source-built assets when packaged static assets are not present.

##### Development Workflow

For active UI development, you can run the Vite dev server instead of rebuilding:

```bash
cd web/packages/studio
pnpm dev
```

This provides hot module replacement (HMR) at the local URL printed by Vite.

When you're ready to test with the FastAPI service, rebuild with
`pnpm build:fastapi`.

##### Running NeMo Helix with Studio

Ensure you have bootstrapped Python dependencies and Studio UI assets:

```bash
make bootstrap
```

Run the interactive setup flow to configure and start local services:

```bash
uv run nemo setup
```

Then start the platform from the repository root:

```bash
# From a source checkout
script/uv run --frozen nemo services run

# Or run everything with quickstart config (builds OPA policy first)
make run

# Or run specific services
uv run nemo services run --services studio,entities

# Or run with a config file for additional settings
NHX_CONFIG_FILE_PATH=packages/nhx_platform/config/local.yaml \
  uv run nemo services run --services studio,entities
```

Visit `http://localhost:8080/studio/` to access the Studio UI.

Run `make install-hooks` from your durable checkout after Python bootstrap.
System-toolchain contributors can use `make TOOLCHAIN=system install-hooks`.
The Helm, Studio, and toolchain checks require Mise and their pinned tools.

## Development

### Running the Development Server

To start a server in development mode:

```bash
# Recommended: builds OPA policy and runs with quickstart config
make run

# Or run directly with the nemo CLI (from an activated venv)
nemo services run

# Or run with a custom config file
nemo services run --config packages/nhx_platform/config/local.yaml
```

For more options and details, see [Local Development](#local-development) below.

### Running Tests

Test running is generally done with `uv run pytest <path>`, at a basic level. Service-specific README files and CI workflow files show the broader test combinations.

### Pre-commit

Run `uv run --frozen pre-commit run -a` to check all files in the repository.

Install hooks explicitly with `make install-hooks` from a durable checkout;
see [Git worktrees](#git-worktrees). Shell activation does not install them.

Lock-consistency hooks run when their inputs change (and during `pre-commit run -a`):

- The Gym host check compares `docker/locks/nhx-gym-host/uv.lock` with the evals plugin's bundled copy. After regenerating the host lock, copy it to `plugins/nemo-evals/src/nemo_evals/gym_registered_agent/nhx-gym-host.uv.lock` and stage both files.
- The web check validates changed package manifests and the workspace catalog against `web/pnpm-lock.yaml` using `pnpm install --lockfile-only --frozen-lockfile --ignore-scripts`. It does not install `node_modules` or run lifecycle scripts. Activate the repository's Flox environment to make pnpm available. If the lock is stale, run `pnpm install --lockfile-only --ignore-scripts` from `web/` and stage the updated lock.

Both checks fail with repair instructions rather than silently skipping or automatically changing locks. The existing unit tests and CI frozen installs remain as backstops.

### IDE Setup

#### Cursor Rules

This project uses Cursor rules to provide AI assistants with project-specific context and guidelines. Rules are stored in `.cursor/rules/` as Markdown files with the `.mdc` extension.

##### Project-Level Rules

Project-level rules apply to all developers working on the codebase and should be committed to version control. These rules help ensure consistency across the team by providing the AI with shared conventions, patterns, and best practices.

To add or maintain project-level rules:

1. Create a new `.mdc` file in `.cursor/rules/` (e.g., `python-testing.mdc`, `api-conventions.mdc`)
2. Write your rule using the standard Cursor rule format with frontmatter:

   ```markdown
   ---
   description: Brief description of what this rule covers
   alwaysApply: false
   ---
   # Rule Title
   
   Rule content...
   ```

3. Commit the file to version control so it's shared with the team

Current project rules:

- `uv.mdc` - Python package management with uv

##### Personal Rules

Personal rules allow individual developers to add their own preferences without affecting other team members. These rules are **not committed to version control**.

To add personal preference rules:

1. Create a new file in `.cursor/rules/personal/` (e.g., `personal/code-style.mdc`, `personal/workflow.mdc`)
2. Write your personal preferences using the same rule format as project rules
3. The entire `personal/` directory is automatically ignored by git (see `.gitignore`)

Personal rules are ideal for:

- Individual coding style preferences
- Personal workflow optimizations
- Tool preferences that differ from team standards
- Experimental rules you're testing before proposing as project-wide

### License Information

`third_party/licenses.jsonl` is protected by code owners responsible for verifying any new dependencies are approved by the open source review board (OSRB) and appropriate tracking bugs are filed.

A snapshot of Python and Go dependencies, versions, and their detected licenses is maintained in `third_party/licenses.jsonl`. The CI linting stage validates that the checked-in license file matches with the detected dependencies. This file can be automatically regenerated by:

```bash
make update-licenses
```

This command uses [osv-scanner](https://github.com/google/osv-scanner) to scan dependencies and generate the license report. It scans the uv-exported Python dependency snapshot plus the Go modules under `services/core/jobs/jobs-launcher` and `services/guardrails/callouts`. The Makefile will automatically download osv-scanner if it's not already installed.

Alternatively, you can use the SDK/license maintenance CLI directly:

```bash
# Generate license reports for Python and Go dependencies
uv run nemo-helix-tools license generate

# Find packages with missing licenses
uv run nemo-helix-tools license find-missing
```

The license generation process creates intermediate JSON files (`third_party/osv-licenses*.json`) which are marked as generated files in `.gitattributes`. The main `third_party/osv-licenses.json` file is the merged artifact used by downstream reports.

License overrides for packages where osv-scanner cannot determine the correct license are maintained in `tools/nemo-helix-tools/src/nemo_helix_tools/license/overrides.yaml`. This YAML file supports comments to document the source of license information.

This may be added as a pre-commit job in the future.

### OpenAPI Specification

A snapshot of the OpenAPI specification is checked in at `openapi/openapi.yaml`. This file is always up to date with the current version of code, and a CI job in the linting phase verifies this. To regenerate the OpenAPI specification:

```bash
make refresh-openapi
```

For more details regarding the OpenAPI specification, see the [OpenAPI README](openapi/README.md).

Automatic generation of this file may be added as a pre-commit job in the future.

### Local Development

For source development, prefer running Python processes directly in your local environment.

#### In-Process Development

`nemo services run` runs NeMo Helix services directly in your local Python environment, which is ideal for active development with fast iteration.

##### Prerequisites

- Python environment set up with `uv sync`
- Any dependent services required by the area you are changing

##### Usage

The simplest way to run locally is with `make run`, which builds the OPA policy and starts all services with the quickstart config:

```bash
make run
```

For more control, invoke the CLI directly. The examples below assume an activated virtual environment; prefix with `uv run` if you don't have one:

```bash
# Run with a custom config file
nemo services run --config path/to/config.yaml

# Run specific services only
nemo services run --services hello-world
nemo services run --services jobs --controllers jobs

# Run a predefined service group
nemo services run --service-group core  # Infrastructure only
nemo services run --service-group api   # Application services
nemo services run --service-group all --controller-group all  # All services and controllers
```

The platform binds to `127.0.0.1:8080` by default. You can customize the host and port:

```bash
nemo services run --host 127.0.0.1 --port 8080
```

To run the platform in the background instead of the foreground, use `nemo services start` (and `nemo services stop` / `nemo services status` to manage it). See `nemo services --help` for the full set of subcommands.

## Contribution License

This project is licensed under the [Apache License, Version 2.0](LICENSE). By
contributing to this project, you agree that your contributions will be licensed
under the same license. All new inbound code contributions must be made under
the Apache License, Version 2.0, without any additional terms or conditions.

All source files must include an SPDX copyright header. For new files, use the
appropriate format for the file type:

**Python / Shell / YAML:**

```python
# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0
```

**TypeScript / JavaScript:**

```typescript
// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0
```

**CSS:**

```css
/* SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved. */
/* SPDX-License-Identifier: Apache-2.0 */
```

A pre-commit hook validates copyright headers automatically. You can also run
the checker manually:

```bash
make check-copyright-headers
```

## Signing Your Work

* We require that all contributors "sign-off" on their commits. This certifies that the contribution is your original work, or you have rights to submit it under the same license, or a compatible license.

  * Any contribution which contains commits that are not Signed-Off will not be accepted.

* To sign off on a commit you simply use the `--signoff` (or `-s`) option when committing your changes:
  ```bash
  $ git commit -s -m "Add cool feature."
  ```
  This will append the following to your commit message:
  ```
  Signed-off-by: Your Name <your@email.com>
  ```

* Full text of the DCO (https://developercertificate.org/):

  ```
    Developer Certificate of Origin
    Version 1.1

    Copyright (C) 2004, 2006 The Linux Foundation and its contributors.

    Everyone is permitted to copy and distribute verbatim copies of this
    license document, but changing it is not allowed.


    Developer's Certificate of Origin 1.1

    By making a contribution to this project, I certify that:

    (a) The contribution was created in whole or in part by me and I
        have the right to submit it under the open source license
        indicated in the file; or

    (b) The contribution is based upon previous work that, to the best
        of my knowledge, is covered under an appropriate open source
        license and I have the right under that license to submit that
        work with modifications, whether created in whole or in part
        by me, under the same open source license (unless I am
        permitted to submit under a different license), as indicated
        in the file; or

    (c) The contribution was provided directly to me by some other
        person who certified (a), (b) or (c) and I have not modified
        it.

    (d) I understand and agree that this project and the contribution
        are public and that a record of the contribution (including all
        personal information I submit with it, including my sign-off) is
        maintained indefinitely and may be redistributed consistent with
        this project or the open source license(s) involved.
  ```
