# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Secret env vars for evals plugin jobs: injected at compile time, read back inside the job.

Both ``compile_evaluate_job`` and ``compile_agent_eval_job`` turn a spec's metric/endpoint secret
references into ``from_secret`` task environment variables. The per-job code differs only in *how*
it walks its own schema to collect ``(env_name, secret_name)`` pairs; the assembly — the
persistent-storage path, the reserved-name guard, and conflict detection — is identical and lives
here.
"""

from __future__ import annotations

import os
from collections.abc import Iterable

from nemo_evals.config import EvaluatorConfig
from nemo_helix_plugin.config import NHX_PREFIX_BASE
from nemo_helix_plugin.jobs.api_factory import EnvironmentVariable, EnvironmentVariableFromSecret
from nemo_helix_plugin.jobs.constants import DEFAULT_JOB_STORAGE_PATH, PERSISTENT_JOB_STORAGE_PATH_ENVVAR
from nemo_helix_plugin.jobs.exceptions import HelixJobCompilationError
from nhx_evals_sdk.resolver_protocols import MissingSecretError, SecretResolver
from nhx_evals_sdk.resolvers import LocalSecretResolver
from nhx_evals_sdk.values.common import SecretRef

#: Step variable carrying the operator's sandbox decision to the job.
GYM_SANDBOX_PLAN_ENVVAR = "NEMO_EVALS_GYM_SANDBOX_PLAN"

#: Env names a job sets itself, so they cannot be sourced from a secret ref. ``SSL_CERT_FILE`` names the CA the job
#: trusts for the platform, which is copied into Harbor and Gym sandboxes: from a secret, a job author would choose
#: which of the worker's files is copied.
RESERVED_SECRET_ENV_NAMES = frozenset({PERSISTENT_JOB_STORAGE_PATH_ENVVAR, GYM_SANDBOX_PLAN_ENVVAR, "SSL_CERT_FILE"})

#: Env prefixes that configure the platform or Evals, so they cannot be sourced from a secret ref.
RESERVED_SECRET_ENV_PREFIXES = (NHX_PREFIX_BASE, EvaluatorConfig.model_config["env_prefix"])


class SecretEnvError(HelixJobCompilationError, ValueError):
    """A job's secret refs cannot be turned into its environment; the submission is rejected with 422."""


class JobEnvSecretSource:
    """Name the env var holding each ``env_secrets`` entry inside a platform job.

    The service injects every secret under its ``env_secrets`` key. No other variable is consulted.

    Args:
        workspace: The job's execution workspace. Used only to format the missing-secret
            error's ``nemo secrets get`` command for an unqualified reference. A qualified
            reference supplies its own workspace. This source checks already-injected env
            variables; it does not fetch secrets or use the workspace to select a variable.

    Example:
        With ``workspace="dev"``, a missing ``SecretRef("openai-key")`` produces the hint
        ``nemo secrets get openai-key --workspace dev``. A missing
        ``SecretRef("team-a/openai-key")`` instead produces
        ``nemo secrets get openai-key --workspace team-a``.
    """

    def __init__(self, *, workspace: str) -> None:
        self._workspace = workspace

    def env_var_for(self, secret_ref: SecretRef, env_name: str) -> str:
        """Return a non-empty injected variable or explain which platform secret is missing."""
        if os.environ.get(env_name):
            return env_name
        workspace, sep, name = secret_ref.root.rpartition("/")
        workspace = workspace if sep else self._workspace
        raise MissingSecretError(
            f"secret {secret_ref.root!r} was not injected into this job's environment. Check the secret exists "
            f"in workspace {workspace!r}: nemo secrets get {name} --workspace {workspace}"
        )


class JobSecretResolver(SecretResolver):
    """Resolve metric secrets inside a platform job from the env names its compiler injected them under.

    Args:
        secret_refs: The ``(env_name, secret_name)`` pairs passed to :func:`build_task_environment`.
            A ref not among them falls back to its own workspace-prefixed names.
    """

    def __init__(self, secret_refs: Iterable[tuple[str, str]]) -> None:
        self._env_names: dict[str, list[str]] = {}
        for env_name, secret_name in secret_refs:
            self._env_names.setdefault(secret_name, []).append(env_name)
        self._fallback = LocalSecretResolver(bare_fallback=False)

    async def resolve_secret(self, secret_ref: SecretRef) -> str | None:
        """Return the secret's injected value, or ``None`` when no candidate variable is set."""
        for env_name in self._env_names.get(secret_ref.root, ()):
            if value := os.environ.get(env_name):
                return value
        return await self._fallback.resolve_secret(secret_ref)


def build_task_environment(secret_refs: Iterable[tuple[str, str]]) -> list[EnvironmentVariable]:
    """Build a task's environment: the persistent-storage path plus ``from_secret`` variables.

    ``secret_refs`` yields ``(env_name, secret_name)`` pairs. Raises if a pair targets a reserved
    env name, or if two pairs map the same env name to different secrets.
    """
    environment = [EnvironmentVariable(name=PERSISTENT_JOB_STORAGE_PATH_ENVVAR, value=DEFAULT_JOB_STORAGE_PATH)]
    resolved: dict[str, str] = {}
    for env_name, secret_name in secret_refs:
        if env_name in RESERVED_SECRET_ENV_NAMES or env_name.upper().startswith(RESERVED_SECRET_ENV_PREFIXES):
            raise SecretEnvError(f"{env_name!r} is reserved and cannot be sourced from secret refs")
        existing = resolved.get(env_name)
        if existing is not None and existing != secret_name:
            raise SecretEnvError(
                f"conflicting secret references for environment variable {env_name!r}: {existing!r} and {secret_name!r}"
            )
        resolved[env_name] = secret_name

    environment.extend(
        EnvironmentVariable(name=env_name, from_secret=EnvironmentVariableFromSecret(name=secret_name))
        for env_name, secret_name in sorted(resolved.items())
    )
    return environment
