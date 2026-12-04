# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

# Platform and architecture detection
UNAME_S := $(shell uname -s)
ARCH := $(shell uname -m)
PLATFORM := $(shell echo $(UNAME_S) | tr '[:upper:]' '[:lower:]')
PROFILE ?= platform
NHX_CONFIG_FILE_PATH ?= packages/nhx_platform/config/local.yaml

# Normalize architecture names and set arch-specific defaults.
ifeq ($(ARCH),x86_64)
	ARCH := amd64
	export BUILD_ARCH ?= linux/amd64
endif
ifeq ($(ARCH),aarch64)
	ARCH := arm64
endif
ifeq ($(ARCH),arm64)
	export BUILD_ARCH ?= linux/arm64
endif
PYTEST_EXTRA ?=
TOOLCHAIN ?= mise
export TOOLCHAIN

# Default development toolchain versions. Keep these aligned with Mise; the
# version-consistency checks validate them in pre-commit and CI.
PYTHON_VERSION ?= 3.13
UV_VERSION := 0.13.4
NODE_VERSION := 22.23.4
PNPM_VERSION := 10.34.5
GO_VERSION := 1.26.10
MISE_MIN_VERSION = $(shell awk -F '"' '/^min_version = / { print $$2; exit }' mise.toml)
BOOTSTRAP_CREATE_VENV ?= 1
BOOTSTRAP_SHELL ?= 1

# Display platform info
$(info local system architecture: $(PLATFORM)/$(ARCH))

# taken from https://marmelab.com/blog/2016/02/29/auto-documented-makefile.html
.PHONY: help
help:
	@echo "Makefile commands:"
	@grep -E '^[a-zA-Z_-][a-zA-Z0-9_/-]*:.*?## .*$$' $(MAKEFILE_LIST) | sort | awk 'BEGIN {FS = ":.*?## "}; {printf "\033[36m%-30s\033[0m %s\n", $$1, $$2}'

.PHONY: toolchain-versions
toolchain-versions: ## Print the system toolchain versions accepted by bootstrap
	@printf 'Python %s\nuv >=%s\nNode.js %s\npnpm %s\nGo %s\n' "$(PYTHON_VERSION)" "$(UV_VERSION)" "$(NODE_VERSION)" "$(PNPM_VERSION)" "$(GO_VERSION)"

DOCKER_BAKE_FILE ?= docker-bake.hcl
DOCKER_TARGET ?= $(if $(TARGET),$(TARGET),docker-cpu)
DOCKER_PLATFORMS ?= $(BUILD_ARCH)
DOCKER_PLATFORM_SET = $(if $(DOCKER_PLATFORMS),--set "*.platform=$(DOCKER_PLATFORMS)",)
DOCKER_BAKE_ALLOW_FS_READ ?=
DOCKER_BAKE_ALLOW_FS_READ_FLAG = $(if $(DOCKER_BAKE_ALLOW_FS_READ), --allow=fs.read=$(DOCKER_BAKE_ALLOW_FS_READ),)

.PHONY: docker-list-targets
docker-list-targets: ## List Docker bake targets
	docker buildx bake -f $(DOCKER_BAKE_FILE) --list=targets

.PHONY: docker-print
docker-print: ## Print Docker bake graph for TARGET, default docker-cpu
	docker buildx bake -f $(DOCKER_BAKE_FILE) --print $(DOCKER_TARGET)

.PHONY: docker-build
docker-build: ## Build Docker bake TARGET without pushing, default docker-cpu
	docker buildx bake$(DOCKER_BAKE_ALLOW_FS_READ_FLAG) -f $(DOCKER_BAKE_FILE) $(DOCKER_TARGET)

.PHONY: docker-load
docker-load: ## Build and load single-platform Docker bake TARGET, default docker-cpu
	docker buildx bake$(DOCKER_BAKE_ALLOW_FS_READ_FLAG) -f $(DOCKER_BAKE_FILE) $(DOCKER_TARGET) $(DOCKER_PLATFORM_SET) --load

.PHONY: docker-check-sources
docker-check-sources: ## Check a loaded IMAGE (e.g. nhx-kaniko), built with NHX_COLLECT_SOURCES=1, carries every component's source
	docker/scripts/check-image-source-coverage.sh "$(or $(IMAGE_REGISTRY),my-registry)/$(IMAGE):$(or $(BAKE_TAG),local)" "$(IMAGE)"

.PHONY: docker-push
docker-push: ## Build and push Docker bake TARGET, default docker-cpu
	docker buildx bake$(DOCKER_BAKE_ALLOW_FS_READ_FLAG) -f $(DOCKER_BAKE_FILE) $(DOCKER_TARGET) --push

.PHONY: refresh-openapi
refresh-openapi:  ## Generate the OpenAPI specification
	$(UV) run --frozen script/generate-openapi-spec.sh

.PHONY: update-web-sdk
update-web-sdk: verify-toolchain ## Regenerate the TypeScript web SDK (web/packages/sdk) from the OpenAPI spec via Orval
	cd web && $(PNPM) gen

.PHONY: update-sdk
update-sdk: build-policy refresh-openapi update-web-sdk vendor update-cli ## Regenerate the OpenAPI spec, web SDK, wheel metadata, and CLI docs

.PHONY: generate-cli-reference-docs
generate-cli-reference-docs: ## Generate the CLI reference documentation
	NHX_CONFIG_FILE_PATH="$(NHX_CONFIG_FILE_PATH)" $(UV) run --frozen packages/nemo_helix_ext/scripts/docs_generator.py all

.PHONY: generate-config-reference-docs
generate-config-reference-docs: ## Generate the platform config reference documentation
	$(UV) run --frozen generate-config-docs

# ============================================================================
# Fern documentation site (docs/fern)
# ============================================================================
# Convenience wrappers around `cd docs/fern && npm run ...` so contributors
# don't have to remember the fern-api invocations. The CI workflows
# (.github/workflows/fern-docs-*.yaml) are the source of truth. See
# docs/fern/README.md and docs/AGENTS.md. First run on a machine:
# `make docs-deps` (and `make docs-login` once for the Fern org).

.PHONY: docs-deps
docs-deps: ## Install the Fern docs tooling (docs/fern node deps)
	cd docs/fern && npm ci

.PHONY: docs
docs: ## Start the Fern docs dev server (local preview, prints a localhost URL)
	cd docs/fern && npm run dev

.PHONY: docs-watch
docs-watch: ## Start Fern docs dev plus a repo-level watcher for docs/** changes
	cd docs/fern && npm run watch

.PHONY: docs-check
docs-check: ## Validate the Fern docs (fern check + validate-mdx + gated-link check)
	cd docs/fern && npm run check

DOCS_TYPED_SNIPPET_PATHS := \
	docs/agents/deploy-agents.mdx \
	docs/agents/optimize-agents.mdx \
	docs/anonymizer/tutorials/preview.mdx \
	docs/garak/targets/index.mdx \
	docs/garak/targets/inference-gateway.mdx \
	docs/auth/authorization/plugin-authorization.mdx \
	docs/auth/authorization/policy-engine.mdx \
	docs/customizer/tutorials/embedding-customization-job.mdx \
	docs/customizer/tutorials/grpo-environment-packages.mdx \
	docs/data-designer/cli.mdx \
	docs/data-designer/index.mdx \
	docs/data-designer/retrieval-sdg.mdx \
	docs/data-designer/tutorials/basics.mdx \
	docs/data-designer/tutorials/seeding.mdx \
	docs/evals/agent-eval/gym-runner.mdx \
	docs/evals/agent-eval/index.mdx \
	docs/get-started/concepts/filtering.mdx \
	docs/guardrails/concepts/configurations/default-configs.mdx \
	docs/guardrails/concepts/inference.mdx \
	docs/guardrails/observability.mdx \
	docs/guardrails/tutorials/content-safety.mdx \
	docs/guardrails/tutorials/injection-detection.mdx \
	docs/guardrails/tutorials/multimodal-data.mdx \
	docs/guardrails/tutorials/parallel-rails.mdx \
	docs/pysdk/client/index.mdx \
	docs/run-inference/about.mdx \
	docs/run-inference/tutorials/deploy-models.mdx \
	docs/run-inference/tutorials/run-inference.mdx \
	docs/run-inference/virtual-models.mdx \
	docs/safe-synthesizer/about/jobs.mdx \
	docs/safe-synthesizer/about/reference.mdx \
	docs/safe-synthesizer/tutorials/differential-privacy.mdx \
	docs/safe-synthesizer/tutorials/safe-synthesizer-101.mdx \
	docs/troubleshooting/studio.mdx

.PHONY: docs-lint-snippets
docs-lint-snippets: docs-check-base-url docs-lint-helm-snippets docs-lint-api-examples ## Check Python snippets, Helm YAML, API examples, and CLI context usage
	$(UV) run --frozen python docs/_scripts/lint_python_snippets.py docs --no-type-check
	$(UV) run --frozen python docs/_scripts/lint_python_snippets.py $(DOCS_TYPED_SNIPPET_PATHS)

.PHONY: docs-lint-helm-snippets
docs-lint-helm-snippets: ## Validate Helm docs YAML syntax, duplicate keys, and chart values nesting
	$(UV) run --frozen python docs/_scripts/lint_helm_snippets.py

.PHONY: docs-lint-api-examples
docs-lint-api-examples: ## Validate OpenAPI examples and bodyless response code samples
	$(UV) run --frozen python docs/_scripts/lint_api_examples.py

.PHONY: docs-check-base-url
docs-check-base-url: ## Flag doc snippets that bypass the CLI context with NHX_BASE_URL
	$(UV) run --frozen python -m docs._scripts.check_base_url_usage docs

.PHONY: docs-check-python-snippets
docs-check-python-snippets: ## Syntax-check and type-check Python snippets in one doc (DOCS_PATH=...)
	@if [ -z "$(strip $(DOCS_PATH))" ]; then echo "Usage: make docs-check-python-snippets DOCS_PATH=docs/customizer/tutorials/import-hf-model.mdx" >&2; exit 2; fi
	$(UV) run --frozen python docs/_scripts/lint_python_snippets.py "$(DOCS_PATH)"

.PHONY: docs-run-notebook
docs-run-notebook: ## Execute one Fern notebook source (DOCS_PATH=.mdx/.ipynb/.md, optional ARGS=...)
	@if [ -z "$(strip $(DOCS_PATH))" ]; then echo "Usage: make docs-run-notebook DOCS_PATH=docs/customizer/tutorials/sft-customization-job.mdx" >&2; exit 2; fi
	$(UV) run --frozen python docs/fern/scripts/run_notebooks.py $(ARGS) "$(DOCS_PATH)"

.PHONY: docs-broken-links
docs-broken-links: ## Report broken links across the built docs
	cd docs/fern && npm run broken-links

.PHONY: docs-fix-links
docs-fix-links: ## Delink references from published pages into gated (unready) pages
	cd docs/fern && npm run fix:gated-links

.PHONY: docs-preview
docs-preview: ## Build a shared Fern preview URL (needs DOCS_FERN_TOKEN)
	cd docs/fern && npm run preview

.PHONY: docs-login
docs-login: ## One-time Fern CLI auth (for the nvidia Fern org)
	npx -y fern-api@latest login

.PHONY: docs-publish
docs-publish: ## Trigger the Publish Fern Docs workflow (normally runs on push to main)
	gh workflow run publish-fern-docs.yaml

.PHONY: update-cli
update-cli: generate-cli-reference-docs ## Regenerate the CLI reference documentation

.PHONY: clean-python
clean-python: ## remove python virtual environment
	rm -rf .venv/

.PHONY: verify-python-version
verify-python-version: verify-toolchain ## Verify Python version and install if necessary
ifeq ($(TOOLCHAIN),mise)
	mise install --locked uv
endif
	@echo "~~~~~~"
	@echo "verifying python version"
	$(UV) python find $(PYTHON_VERSION) || $(UV) python install $(PYTHON_VERSION)

# Phony rather than a file target: a `.venv/bin/python` that already exists says
# nothing about which interpreter it is, so changing PYTHON_VERSION has to force
# a rebuild. Order-only prerequisite keeps tool resolution out of the recipe.
.PHONY: .venv
.venv: | verify-python-version ## Create a Python virtual environment
	@echo "~~~"
	@current=$$([ -x .venv/bin/python ] && .venv/bin/python -c 'import sys; print("%d.%d.%d" % sys.version_info[:3])' 2>/dev/null); \
	case "$$current" in \
		"$(PYTHON_VERSION)"|"$(PYTHON_VERSION)".*) exit 0 ;; \
	esac; \
	if [ "$(BOOTSTRAP_CREATE_VENV)" = "0" ]; then \
		if [ -n "$$current" ]; then \
			echo "BOOTSTRAP_CREATE_VENV=0 but .venv is on Python $$current, not $(PYTHON_VERSION)"; \
		else \
			echo "BOOTSTRAP_CREATE_VENV=0 but .venv/bin/python is missing or not runnable"; \
		fi; \
		echo "Create .venv manually, or run make again without BOOTSTRAP_CREATE_VENV=0."; \
		exit 1; \
	fi; \
	if [ -n "$$current" ]; then \
		echo "recreating .venv on Python $(PYTHON_VERSION) (was $$current)"; \
	elif [ -d .venv ]; then \
		echo "replacing unusable .venv with Python $(PYTHON_VERSION)"; \
	else \
		echo "setting up a venv with uv"; \
	fi; \
	$(UV) venv --python $(PYTHON_VERSION) --seed $$([ -d .venv ] && echo --clear)

# Optional escape hatch for local plugin packages that cannot participate in the
# root uv workspace/lock. Leave empty for the normal monorepo bootstrap path.
BOOTSTRAP_LOCAL_PLUGIN_DIRS ?=

.PHONY: bootstrap-python
bootstrap-python: verify-python-version verify-compiler ## Bootstrap Python dependencies.
	@echo "~~~~~~"
	@echo "installing python dependencies"
	$(UV) sync --python $(PYTHON_VERSION) --frozen --all-packages
	@if [ -n "$(strip $(BOOTSTRAP_LOCAL_PLUGIN_DIRS))" ]; then \
		$(MAKE) bootstrap-plugins BOOTSTRAP_LOCAL_PLUGIN_DIRS="$(BOOTSTRAP_LOCAL_PLUGIN_DIRS)"; \
	fi
	@if [ "$(filter bootstrap-python,$(MAKECMDGOALS))" = "bootstrap-python" ]; then \
		echo "Run the CLI with: script/uv run --frozen nemo --help"; \
	fi

ifeq ($(TOOLCHAIN),mise)
TOOLCHAIN_EXEC := mise exec --
else ifneq ($(TOOLCHAIN),system)
$(error TOOLCHAIN must be either mise or system)
endif
UV := "$(CURDIR)/script/uv"
NODE_EXEC := $(TOOLCHAIN_EXEC)
PNPM := $(NODE_EXEC) pnpm

.PHONY: bootstrap-tools
bootstrap-tools: verify-toolchain ## Install the full locked developer toolchain
ifeq ($(TOOLCHAIN),mise)
	mise install --locked
endif

.PHONY: verify-toolchain
verify-toolchain: ## Verify Mise or the system toolchain is available
ifeq ($(TOOLCHAIN),mise)
	@command -v mise >/dev/null || { echo "Install Mise or use TOOLCHAIN=system." >&2; exit 1; }
	@version=$$(mise --version | awk '$$1 ~ /^[0-9]+\.[0-9]+\.[0-9]+$$/ { print $$1; exit }'); \
	if ! awk -v actual="$$version" -v required="$(MISE_MIN_VERSION)" 'BEGIN { \
		if (split(actual, a, ".") != 3 || split(required, r, ".") != 3) exit 1; \
		for (i = 1; i <= 3; i++) { \
			if (a[i] + 0 > r[i] + 0) exit 0; \
			if (a[i] + 0 < r[i] + 0) exit 1; \
		} \
	}'; then \
		echo "Mise $(MISE_MIN_VERSION) or newer is required; found $${version:-an unrecognized version}." >&2; \
		echo "Upgrade Mise before bootstrap (Homebrew: brew update, then brew upgrade mise)." >&2; \
		exit 1; \
	fi
	@project_config="$$(pwd -P)/mise.toml"; \
	if ! mise config ls --json | grep -Fq "\"$$project_config\""; then \
		echo "Mise did not load $$project_config; refusing to install unconfigured tools." >&2; \
		echo "Run mise doctor and check ignored configs, MISE_* overrides, and the checkout path." >&2; \
		exit 1; \
	fi
else
	@bash script/verify-system-toolchain.sh
endif

.PHONY: verify-compiler
verify-compiler: ## Verify a C compiler is available for Python package builds
	@if ! command -v cc >/dev/null 2>&1; then \
		echo "A C compiler is required for Python package builds (for example, annoy)." >&2; \
		echo "Install Xcode Command Line Tools on macOS or build-essential on Debian/Ubuntu." >&2; \
		exit 1; \
	fi

.PHONY: verify-pnpm
verify-pnpm: verify-toolchain ## Verify pnpm is available for Studio bootstrap
ifeq ($(TOOLCHAIN),system)
	@bash script/verify-system-toolchain.sh web
endif
	@$(PNPM) --version || { \
		echo "pnpm not found."; \
		echo "Run make bootstrap-studio or use TOOLCHAIN=system with pnpm on PATH."; \
		exit 1; \
	}

.PHONY: verify-node-version
verify-node-version: verify-pnpm ## Verify pnpm and Node.js satisfy Studio's package engine
	@echo "~~~~~~"
	@echo "verifying Node.js version from web/package.json engines"
	@$(TOOLCHAIN_EXEC) bash script/verify-node-version.sh

.PHONY: bootstrap-studio
bootstrap-studio: verify-toolchain ## Install web dependencies and build Studio assets for FastAPI
ifeq ($(TOOLCHAIN),mise)
	mise install --locked node pnpm
endif
	$(MAKE) verify-node-version
	@echo "~~~~~~"
	@echo "installing Studio web dependencies and building FastAPI assets"
	cd web && CI=true $(PNPM) install --frozen-lockfile
	cd web && $(PNPM) --filter nemo-studio-ui build:fastapi

.PHONY: build-plugin-web
build-plugin-web: verify-node-version ## Build Studio plugin web UIs into plugins/*/src/*/web/dist
	$(NODE_EXEC) bash script/build-plugin-web.sh

.PHONY: bootstrap-plugins
bootstrap-plugins: .venv ## Install editable plugin packages not covered by the root uv workspace
	@echo "~~~~~~"
	@echo "installing editable local plugin packages: $(BOOTSTRAP_LOCAL_PLUGIN_DIRS)"
	@editable_args=""; \
	for plugin in $(BOOTSTRAP_LOCAL_PLUGIN_DIRS); do \
		if [ ! -f "$$plugin/pyproject.toml" ]; then \
			echo "configured local plugin $$plugin is missing pyproject.toml"; \
			exit 1; \
		fi; \
		editable_args="$$editable_args -e $$plugin"; \
	done; \
	if [ -n "$$editable_args" ]; then \
		$(UV) pip install --python .venv/bin/python $$editable_args; \
	else \
		echo "no local plugin packages configured, skipping"; \
	fi

.PHONY: bootstrap
bootstrap: bootstrap-tools ## Bootstrap the local dev environment, including Studio assets
	$(MAKE) bootstrap-python
	@if ! $(MAKE) bootstrap-studio; then \
		echo ""; \
		echo "warning: optional Studio asset bootstrap did not complete."; \
		echo "Studio will be unavailable at http://localhost:8080/studio/ until assets are built."; \
		echo "Check the output above, then rerun:"; \
		echo "  make bootstrap-studio"; \
	fi
	@if ! $(MAKE) build-plugin-web; then \
		echo ""; \
		echo "warning: optional plugin UI build did not complete."; \
		echo "Plugin pages such as Agent Hardening will be missing from Studio until they are built."; \
		echo "Check the output above, then rerun:"; \
		echo "  make build-plugin-web"; \
	fi
	@echo "bootstrap completed"
	@if [ "$(BOOTSTRAP_SHELL)" = "1" ] && [ -z "$${CI:-}" ] && [ -t 0 ] && [ -t 1 ] && \
		[ "$${VIRTUAL_ENV:-}" != "$(CURDIR)/.venv" ]; then \
		$(MAKE) dev-shell; \
	else \
		echo "Open the development shell with: make dev-shell"; \
	fi

.PHONY: dev-shell
ifeq ($(TOOLCHAIN),system)
dev-shell: bootstrap-python
endif
# Use temporary startup files to activate after the user's normal configuration.
# Zsh's .zshenv adapter preserves custom ZDOTDIR settings for .zshrc and .zlogout.
dev-shell: ## Sync the Python environment and open the development shell
	@unset MAKEFLAGS MFLAGS MAKELEVEL; \
	shell="$${SHELL:-/bin/sh}"; \
	if [ "$(TOOLCHAIN)" = "mise" ]; then \
		case "$$shell" in \
			bash|*/bash|zsh|*/zsh) \
				init_dir=$$(mktemp -d "$${TMPDIR:-/tmp}/nemo-dev-shell.XXXXXX") || exit $$?; \
				trap 'rm -rf "$$init_dir"' EXIT; \
				case "$$shell" in \
					bash|*/bash) \
						printf '%s\n' \
							'if [ -f "$$HOME/.bashrc" ]; then . "$$HOME/.bashrc"; fi' \
							'if ! typeset -f _mise_hook >/dev/null; then eval "$$(mise activate bash)"; fi' > "$$init_dir/bashrc"; \
						MISE_SHELL=bash "$$shell" --rcfile "$$init_dir/bashrc" -i; \
						;; \
					zsh|*/zsh) \
						printf '%s\n' \
							'if [ "$$NHX_DEV_ZDOTDIR_SET" = x ]; then export ZDOTDIR="$$NHX_DEV_ZDOTDIR"; else unset ZDOTDIR; fi' \
							'if [ -f "$${ZDOTDIR-$$HOME}/.zshenv" ]; then . "$${ZDOTDIR-$$HOME}/.zshenv"; fi' \
							'NHX_DEV_ZDOTDIR_SET=$${ZDOTDIR+x}; NHX_DEV_ZDOTDIR=$${ZDOTDIR-}' \
							'export ZDOTDIR="$$NHX_DEV_INIT_DIR"' > "$$init_dir/.zshenv"; \
						printf '%s\n' \
							'if [ "$$NHX_DEV_ZDOTDIR_SET" = x ]; then export ZDOTDIR="$$NHX_DEV_ZDOTDIR"; else unset ZDOTDIR; fi' \
							'unset NHX_DEV_ZDOTDIR_SET NHX_DEV_ZDOTDIR NHX_DEV_INIT_DIR' \
							'if [ -f "$${ZDOTDIR-$$HOME}/.zshrc" ]; then . "$${ZDOTDIR-$$HOME}/.zshrc"; fi' \
							'if ! typeset -f _mise_hook >/dev/null; then eval "$$(mise activate zsh)"; fi' > "$$init_dir/.zshrc"; \
						NHX_DEV_ZDOTDIR_SET="$${ZDOTDIR+x}" NHX_DEV_ZDOTDIR="$${ZDOTDIR-}" \
							NHX_DEV_INIT_DIR="$$init_dir" ZDOTDIR="$$init_dir" MISE_SHELL=zsh "$$shell" -i; \
						;; \
				esac; \
				exit $$?; \
				;; \
		esac; \
	fi; \
	case "$$shell" in \
		fish|*/fish) \
			init='if not functions -q __mise_env_eval; mise activate fish | source; end'; \
			if [ "$(TOOLCHAIN)" = "mise" ]; then \
				exec "$$shell" --interactive --init-command="$$init"; \
			fi; \
			exec "$$shell" --interactive --init-command='source .venv/bin/activate.fish'; \
			;; \
	esac; \
	export VIRTUAL_ENV="$(CURDIR)/.venv"; \
	export PATH="$$VIRTUAL_ENV/bin:$$PATH"; \
	if [ "$(TOOLCHAIN)" = "mise" ]; then \
		mise run prepare-dev || exit $$?; \
		exec mise en; \
	fi; \
	exec "$$shell"

.PHONY: install-hooks
install-hooks: ## Install Git hooks from this checkout after Python bootstrap
	$(UV) run --frozen pre-commit install

.PHONY: run
run: build-policy ## Run the NeMo Helix locally with Docker job backend
	NHX_CONFIG_FILE_PATH=${NHX_CONFIG_FILE_PATH} $(UV) run nemo services run

.PHONY: clean
clean: clean-python ## Clean the NeMo Helix DB, files, and Python virtual environment
	rm -f /tmp/nhx-platform.db*
	rm -rf /tmp/nhx-files

.PHONY: update-licenses
update-licenses: ## Update the third_party/license.txt file with the latest licenses
	$(UV) sync --inexact
	$(UV) run --frozen nemo-helix-tools license generate

.PHONY: check-licenses
check-licenses: ## Check that license files are up to date
	LICENSE_DIR="$$(pwd)/third_party" && \
	export LICENSE_NAME="licenses_ci.jsonl" && \
	export PATH="$$HOME/.local/bin:$$PATH" && \
	$(MAKE) update-licenses && \
	diff third_party/licenses.jsonl "$${LICENSE_DIR}/$${LICENSE_NAME}" && \
	$(UV) run --frozen nemo-helix-tools license find-missing

CMD_COPYRIGHT_HEADER_FIXER := $(UV) run python tools/lint/copyright_fixer.py
.PHONY: update-copyright-headers
update-copyright-headers: ## Updates copyright headers across all files
	$(CMD_COPYRIGHT_HEADER_FIXER)

.PHONY: check-copyright-headers
check-copyright-headers: ## Checks to see if all copyright headers are appropriate
	$(CMD_COPYRIGHT_HEADER_FIXER) --check

.PHONY: lint
lint: ## Run all linters (licenses, openapi, config docs, python style/types, wheel metadata, auth config)
	$(TOOLCHAIN_EXEC) bash tools/lint/lint-all.sh

LINT_FIX_VERIFY ?= 0

.PHONY: lint-fix
lint-fix: ## Auto-fix lint issues (set LINT_FIX_VERIFY=1 to also run CI lint checks)
	LINT_FIX_VERIFY=$(LINT_FIX_VERIFY) $(TOOLCHAIN_EXEC) bash tools/lint/lint-fix.sh

.PHONY: test-github-scripts
test-github-scripts: verify-node-version ## Run unit tests for GitHub JavaScript scripts
	@test -x web/node_modules/.bin/eslint || { \
		echo "Studio dependencies are required. Run make bootstrap-studio first."; \
		exit 1; \
	}
	$(TOOLCHAIN_EXEC) node --test .github/scripts/tests/*.test.cjs

.PHONY: lint-github-scripts
lint-github-scripts: verify-node-version ## Lint and format-check GitHub JavaScript scripts
	@test -x web/node_modules/.bin/eslint || { \
		echo "Studio dependencies are required. Run make bootstrap-studio first."; \
		exit 1; \
	}
	$(TOOLCHAIN_EXEC) web/node_modules/.bin/eslint --config .github/eslint.config.mjs .github/scripts --max-warnings 0
	$(TOOLCHAIN_EXEC) web/node_modules/.bin/prettier --check .github/scripts

.PHONY: check-github-scripts
check-github-scripts: test-github-scripts lint-github-scripts ## Test, lint, and format-check GitHub JavaScript scripts

.PHONY: vendor
vendor: ## Refresh the nemo-helix wheel metadata generated from [tool.bundle-package]
	$(UV) run --no-sync nemo-helix-tools vendor bundle-metadata

# ============================================================================
# Python Testing Targets
# ============================================================================

.PHONY: test
test: test-unit  ## Run all Python unit tests (fast tests without infrastructure dependencies)


# In CI (e.g. GitLab sets CI=true): quiet progress for readable logs. Locally: verbose.
PYTEST_VERBOSITY := $(if $(filter true,$(CI)),-q,-v)
PYTEST_WORKERS ?= auto
PYTEST_MAX_WORKERS ?= 16
PYTEST_DIST ?= loadscope
PYTEST_MAX_WORKER_RESTART ?= 2
PYTEST_CMD = env PYTHONWARNINGS="ignore::UserWarning:pytest_only.version" $(UV) run --frozen \
	pytest \
	-n $(PYTEST_WORKERS) --maxprocesses=$(PYTEST_MAX_WORKERS) \
	--max-worker-restart=$(PYTEST_MAX_WORKER_RESTART) \
	--dist $(PYTEST_DIST) --timeout=120 $(PYTEST_VERBOSITY) $(PYTEST_EXTRA)

# PYTEST_COVERAGE=false skips coverage on CI legs whose reports nothing reads.
# pytest-cov writes each report after the last test, re-analysing every measured source file, so
# reports sit on the job's critical path. Recursive (=) so a target can override PYTEST_COV_REPORTS.
PYTEST_COV_REPORTS = --cov-report json:coverage.json --cov-report xml:coverage.xml
PYTEST_COV_OPTS = $(if $(filter false,$(PYTEST_COVERAGE)),,--cov=src --cov=packages $(PYTEST_COV_REPORTS))
PYTEST_CI_OPTS = $(PYTEST_COV_OPTS) \
	--junitxml=report.xml \
	--durations=25 \
	-p no:faulthandler

# Per-worker crash dumps (see conftest.py), uploaded by CI when a job fails. pytest's own
# faulthandler would point them at stderr, which xdist never forwards, hence -p no:faulthandler.
PYTEST_CRASH_DUMP_DIR ?= crash-dumps

# CI-only wall-clock timeout. Send SIGINT first so pytest can flush junit,
# coverage, and crash artifacts; if cleanup hangs, SIGKILL follows later.
PYTEST_CI_TIMEOUT ?= 1800
PYTEST_CI_KILL_AFTER ?= 600
PYTEST_CI_CMD = timeout --signal=INT --kill-after=$(PYTEST_CI_KILL_AFTER)s $(PYTEST_CI_TIMEOUT)s \
	env PYTEST_CRASH_DUMP_DIR=$(PYTEST_CRASH_DUMP_DIR) $(PYTEST_CMD)

# Unit/default runs keep ``loadscope`` so tests from the same module/class stay
# on one worker and reuse normal pytest fixtures efficiently. The integration
# targets collect tests that share real external resources (Docker containers,
# service ports, etc.). Those tests can mark the resource with ``xdist_group``,
# but pytest-xdist only honors those labels under ``loadgroup``. Both local and
# CI integration runs therefore use ``loadgroup`` while unit runs keep
# ``loadscope``.
test-integration test-integration-ci: PYTEST_DIST := loadgroup

# A killed integration worker never tears down its containers and ports, so replacing it re-runs
# the group against resources the dead worker still holds. Unit workers own nothing external.
test-integration test-integration-ci: PYTEST_MAX_WORKER_RESTART := 0

# A lost CI unit worker is almost always a test past --timeout. loadscope requeues that test with
# its scope, so each replacement re-collects the suite only to time out again and the job hits its
# wall clock without naming the test. Fail fast in CI; local runs keep the default restarts.
test-unit-ci: PYTEST_MAX_WORKER_RESTART := 0

# coverage-comment combines the unit legs' .coverage files and writes its own report, so the legs
# write none. `--cov-report=` alone makes pytest-cov skip reporting; it still combines and saves
# .coverage.
test-unit-ci: PYTEST_COV_REPORTS := --cov-report=

.PHONY: test-unit
test-unit: ## Run Python unit tests across all packages and services
	@echo "Running Python unit tests across all packages and services..."
	$(PYTEST_CMD) -m unit

.PHONY: test-unit-ci
test-unit-ci: ## Run Python unit tests with coverage for CI
	@echo "Running Python unit tests with coverage..."
	$(PYTEST_CI_CMD) $(PYTEST_CI_OPTS) -m unit

.PHONY: test-integration
test-integration: ## Run Python integration tests (tests service interfaces and interactions)
	@echo "Running Python integration tests..."
	$(PYTEST_CMD) -m integration

.PHONY: test-integration-ci
test-integration-ci: ## Run Python integration tests (tests service interfaces and interactions)
	@echo "Running Python integration tests..."
	$(PYTEST_CI_CMD) $(PYTEST_CI_OPTS) -m integration

.PHONY: test-gpu-integration
test-gpu-integration: ## Run Python gpu integration tests (tests service interfaces and interactions)
	# We run tests serially, because if any use the GPU they cannot share it
	@echo "Using extra: ${EXTRA}"
	@echo "Running Python gpu integration tests..."
	$(PYTEST_CMD) -m gpu_integration


.PHONY: test-gpu-integration-ci
test-gpu-integration-ci: ## Run Python integration gpu tests (tests service interfaces and interactions)
	# We run tests serially, because if any use the GPU they cannot share it
	@echo "Using extra: ${EXTRA}"
	@echo "Running Python gpu integration tests..."
	$(PYTEST_CI_CMD) $(PYTEST_CI_OPTS) -m gpu_integration

.PHONY: test-all-script
test-all-script: ## Run all unit tests using the helper script (with summary)
	@echo "Running all unit tests with summary..."
	$(UV) run --frozen python tools/run_all_tests.py

.PHONY: test-e2e
test-e2e: ## Run e2e tests against nemo services (starts/stops services automatically)
	@echo "Running e2e tests..."
	$(UV) run --frozen pytest e2e -v --run-e2e --junitxml=report.xml $(PYTEST_EXTRA)

.PHONY: test-regression
test-regression: ## Run Python regression tests (functional microservice baseline tests)
	@echo "Running Python regression tests..."
	$(UV) run --frozen pytest -v -m regression

.PHONY: test-all
test-all: ## Run all Python tests (unit, integration, e2e, regression)
	@echo "Running all Python tests..."
	$(UV) run --frozen pytest -v -m "not canary and not skip_in_ci"

.PHONY: test-canary
test-canary: ## Run canary tests against deployed environments
	@echo "Running canary tests..."
	$(UV) run --frozen pytest -v -m canary

.PHONY: test-coverage
test-coverage: ## Run tests with coverage reporting
	@echo "Running tests with coverage..."
	$(UV) run --frozen pytest -v --cov --cov-report=html --cov-report=term --cov-report=xml
	@echo "Coverage report generated in htmlcov/index.html"

.PHONY: test-coverage-report
test-coverage-report: ## Generate and display coverage report (run after test-coverage)
	@echo "Opening coverage report..."
	@command -v open >/dev/null 2>&1 && open htmlcov/index.html || \
	 command -v xdg-open >/dev/null 2>&1 && xdg-open htmlcov/index.html || \
	 echo "Coverage report is at htmlcov/index.html"

.PHONY: test-package
test-package: ## Run tests for a specific package (usage: make test-package PACKAGE=nhx_common)
ifndef PACKAGE
	$(error PACKAGE is not set. Usage: make test-package PACKAGE=<package_name>)
endif
	@echo "Running tests for package: $(PACKAGE)..."
	$(UV) run --frozen pytest -v packages/$(PACKAGE)/tests/

.PHONY: test-agents-mini-swe-agent
test-agents-mini-swe-agent: ## Run Mini-SWE-Agent adapter integration tests with its optional harness installed
	# Fail on missing harnesses instead of passing with every test skipped.
	$(UV) run --frozen --package nemo-agents-plugin --extra mini-swe-agent --extra test \
		python -c 'import minisweagent'
	$(UV) run --frozen --package nemo-agents-plugin --extra mini-swe-agent --extra test \
		pytest -v plugins/nemo-agents/tests/integration/test_fabric_mini_swe_agent.py

.PHONY: test-agents-nooa
test-agents-nooa: ## Run NOOA adapter integration tests with its optional harness installed
	# Fail on missing harnesses instead of passing with every test skipped.
	$(UV) run --frozen --package nemo-agents-plugin --extra nooa --extra test \
		python -c 'import nooa_cli; import nooa_bench'
	$(UV) run --frozen --package nemo-agents-plugin --extra nooa --extra test \
		pytest -v plugins/nemo-agents/tests/integration/test_fabric_nooa.py

.PHONY: test-agents-claude
test-agents-claude: ## Run Claude Code adapter integration tests with its optional harness installed
	# Fail on missing harnesses instead of passing with every test skipped.
	$(UV) run --frozen --package nemo-agents-plugin --extra claude --extra test \
		python -c 'import claude_agent_sdk'
	$(UV) run --frozen --package nemo-agents-plugin --extra claude --extra test \
		pytest -v plugins/nemo-agents/tests/integration/test_fabric_claude.py

.PHONY: test-agents-codex
test-agents-codex: ## Run Codex adapter integration tests with its optional harness installed
	# Fail on missing harnesses instead of passing with every test skipped.
	$(UV) run --frozen --package nemo-agents-plugin --extra codex --extra test \
		python -c 'import openai_codex'
	$(UV) run --frozen --package nemo-agents-plugin --extra codex --extra test \
		pytest -v plugins/nemo-agents/tests/integration/test_fabric_codex.py

.PHONY: test-agents-hermes
test-agents-hermes: ## Run Hermes adapter integration tests with its isolated harness installed
	$(UV) run --frozen --package nemo-agents-plugin --extra test bash script/dev-install-hermes.sh
	ADAPTER_PYTHON="$(CURDIR)/.venv-hermes/bin/python" \
		$(UV) run --frozen --package nemo-agents-plugin --extra test \
		pytest -v plugins/nemo-agents/tests/integration/test_fabric_hermes.py

.PHONY: test-deployments-openshell
test-deployments-openshell: ## Run OpenShell deployment backend unit tests with the [openshell] extra installed
	$(UV) run --frozen --all-packages --extra openshell \
		pytest -v plugins/nemo-deployments/tests/unit/backends/openshell/ \
		packages/nemo_helix_plugin/tests/client/test_openshell_provider_client.py \
		plugins/nemo-deployments/tests/unit/test_credential_driver.py \
		packages/nemo_helix_plugin/tests/openshell/
	$(UV) run --frozen --all-packages --extra openshell --group typecheck ty check \
		packages/nemo_helix_plugin/src/nemo_helix_plugin/openshell/provider_client.py \
		packages/nemo_helix_plugin/tests/client/test_openshell_typing.py

.PHONY: test-jobs-openshell
test-jobs-openshell: ## Run OpenShell job backend unit + integration tests with the [openshell] extra installed
	$(UV) run --frozen --all-packages --extra openshell \
		pytest -v services/core/jobs/tests/controllers/test_openshell_backend.py \
		services/core/jobs/tests/integration/test_openshell_job_integration.py

.PHONY: test-service
test-service: ## Run tests for a specific service (usage: make test-service SERVICE=evaluator)
ifndef SERVICE
	$(error SERVICE is not set. Usage: make test-service SERVICE=<service_name>)
endif
	@echo "Running tests for service: $(SERVICE)..."
	$(UV) run --frozen pytest -v services/$(SERVICE)/tests/


.PHONY: test-fast
test-fast: ## Run fast tests only (excludes slow, e2e, integration marked tests)
	@echo "Running fast tests..."
	$(UV) run --frozen pytest -v -m "unit and not slow"

.PHONY: test-watch
test-watch: ## Run tests in watch mode (requires pytest-watch)
	@echo "Running tests in watch mode..."
	$(UV) run --frozen ptw -- -v

.PHONY: test-debug
test-debug: ## Run tests with debugging output (verbose, no capture, show locals)
	@echo "Running tests in debug mode..."
	$(UV) run --frozen pytest -vvv -s --tb=long --showlocals

.PHONY: test-failed
test-failed: ## Re-run only the tests that failed in the last run
	@echo "Re-running failed tests..."
	$(UV) run --frozen pytest -v --lf

.PHONY: test-clean
test-clean: ## Clean test artifacts (coverage, cache, etc.)
	@echo "Cleaning test artifacts..."
	rm -rf .pytest_cache
	rm -rf htmlcov
	rm -rf .coverage
	rm -rf coverage.xml
	rm -rf .tox
	find . -type d -name "__pycache__" -exec rm -rf {} + 2>/dev/null || true
	find . -type f -name "*.pyc" -delete 2>/dev/null || true
	@echo "Test artifacts cleaned"

.PHONY: test-list
test-list: ## List all available tests without running them
	@echo "Listing all tests..."
	$(UV) run --frozen pytest --collect-only -q

.PHONY: test-markers
test-markers: ## List all available pytest markers
	@echo "Available pytest markers:"
	$(UV) run --frozen pytest --markers

.PHONY: test-policy
test-policy: ## Run OPA policy tests for auth service
	@echo "Running OPA policy tests..."
	$(TOOLCHAIN_EXEC) opa test services/core/auth/src/nhx/core/auth/app/policies services/core/auth/src/nhx/core/auth/app/policy_tests services/core/auth/src/nhx/core/auth/assets/static-authz.yaml -v

# Policy WASM bundle paths
ASSETS_DIR := services/core/auth/src/nhx/core/auth/assets

.PHONY: build-policy
build-policy: ## Build OPA policies into WASM bundle
	$(TOOLCHAIN_EXEC) ./script/build_policy_wasm.sh

.PHONY: check-policy
check-policy: ## Verify WASM bundle is up-to-date with policies
	@echo "Checking if policy.wasm is up-to-date..."
	@cp $(ASSETS_DIR)/policy.wasm $(ASSETS_DIR)/policy.wasm.bak 2>/dev/null || true
	@$(MAKE) build-policy >/dev/null 2>&1
	@if ! cmp -s $(ASSETS_DIR)/policy.wasm $(ASSETS_DIR)/policy.wasm.bak 2>/dev/null; then \
		mv $(ASSETS_DIR)/policy.wasm.bak $(ASSETS_DIR)/policy.wasm 2>/dev/null || true; \
		echo "ERROR: policy.wasm is out of date. Run 'make build-policy' and commit the result."; \
		exit 1; \
	fi
	@rm -f $(ASSETS_DIR)/policy.wasm.bak
	@echo "policy.wasm is up-to-date"


.PHONY: build-jobs-launcher
build-jobs-launcher:
	@echo "Building jobs launcher binary..."
	cd services/core/jobs/jobs-launcher/ && $(TOOLCHAIN_EXEC) ./build-manual.sh

.PHONY: test-jobs-launcher
test-jobs-launcher:
	@echo "Testing jobs launcher binary..."
	cd services/core/jobs/jobs-launcher/ && $(TOOLCHAIN_EXEC) go test ./... -v

.PHONY: test-e2e-docker
test-e2e-docker: ## Run e2e tests using docker
	@echo "Running e2e tests with docker..."
	$(UV) run --frozen pytest e2e --docker -v --junitxml=report.xml $(PYTEST_EXTRA)

.PHONY: test-e2e-docker-auth
test-e2e-docker-auth: ## Run e2e tests using docker and auth
	@echo "Running e2e tests with docker and auth..."
	$(UV) run --frozen pytest e2e --docker --feature auth -v --junitxml=report.xml

.PHONY: test-e2e-docker-gpu
test-e2e-docker-gpu: ## Run GPU e2e tests using docker (requires GPU host and GPU config)
	@echo "Running GPU e2e tests with docker..."
	$(UV) run --frozen pytest e2e --docker --feature gpu -v --junitxml=report.xml

.PHONY: test-e2e-kubernetes
test-e2e-kubernetes: ## Run e2e tests against Kubernetes (set NHX_E2E_CLUSTER_URL)
	@echo "Running e2e tests with Kubernetes..."
	$(UV) run --frozen pytest e2e --kubernetes -v -n 2 --junitxml=report-kubernetes.xml

.PHONY: test-e2e-kubernetes-network-policies
test-e2e-kubernetes-network-policies: ## Set up local kind with Calico and run the Chainsaw NetworkPolicy smoke test
	@echo "Running Chainsaw NetworkPolicy e2e smoke test..."
	e2e/k8s/scripts/run_network_policy_e2e.sh

.PHONY: test-e2e-kubernetes-auth
test-e2e-kubernetes-auth: ## Run e2e tests against Kubernetes with auth enabled (set NHX_E2E_CLUSTER_URL)
	@echo "Running e2e tests with Kubernetes and feature auth enabled..."
	$(UV) run --frozen pytest e2e --kubernetes --feature auth -n 2 -v --junitxml=report-kubernetes-auth.xml

.PHONY: test-e2e-kubernetes-kai
test-e2e-kubernetes-kai: ## Run KAI Scheduler e2e tests against Kubernetes (set NHX_E2E_CLUSTER_URL)
	@echo "Running e2e tests with Kubernetes and feature kai-scheduler..."
	$(UV) run --frozen pytest e2e --kubernetes --feature kai-scheduler -v --junitxml=report-kubernetes-kai.xml

.PHONY: test-e2e-kubernetes-gpu
test-e2e-kubernetes-gpu: ## Run GPU e2e tests against Kubernetes (requires GPU nodes; set NHX_E2E_CLUSTER_URL)
	@echo "Running GPU e2e tests with Kubernetes with feature gpu enabled..."
	$(UV) run --frozen pytest e2e --kubernetes --feature gpu -v --junitxml=report-kubernetes-gpu.xml

.PHONY: benchmark-guardrails
benchmark-guardrails: ## Run nemo-guardrails IGW benchmark sweep (set BENCHMARK_ARGS for extra flags)
	@echo "Running nemo-guardrails IGW benchmark..."
	$(UV) run --frozen --package nemo-guardrails-plugin --extra bench \
		python -m nemo_guardrails_plugin.benchmarks.run $(BENCHMARK_ARGS)
