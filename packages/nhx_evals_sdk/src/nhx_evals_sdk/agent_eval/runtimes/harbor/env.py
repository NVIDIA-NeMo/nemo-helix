# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Hand ``env_secrets`` and ``env_vars`` to a Harbor agent.

Harbor receives ``${NAME}`` templates naming the env var that already holds each secret
(:func:`harbor_env_templates`), so no value is copied or written to ``os.environ``. ``env_vars`` are
checked against what Harbor would mishandle (:func:`validate_harbor_env`).
"""

from __future__ import annotations

import logging
import re
from collections.abc import Mapping

from nhx_evals_sdk.agent_eval.runtimes.provenance import require_no_plaintext_credentials
from nhx_evals_sdk.agent_eval.runtimes.secrets import env_secret_vars
from nhx_evals_sdk.resolver_protocols import EnvSecretSource
from nhx_evals_sdk.values.common import SecretRef

logger = logging.getLogger(__name__)

#: Copy of Harbor's ``harbor.utils.env._SENSITIVE_KEY_RE``: Harbor masks ``AgentConfig.env`` values under
#: matching keys in ``config.json`` and scrubs those values from every trial file. Copied because Harbor
#: is an optional SDK extra and ``HarborRuntimeConfig`` must validate without it; a test pins it to
#: Harbor's pattern and flags.
HARBOR_SENSITIVE_ENV_KEY_RE = re.compile(r"(KEY|SECRET|TOKEN(?!S)|PASSWORD|CREDENTIAL|AUTH)", re.IGNORECASE)


def harbor_env_templates(env_secrets: Mapping[str, SecretRef], source: EnvSecretSource) -> dict[str, str]:
    """Map each ``env_secrets`` key to a ``${<source var>}`` template Harbor expands when it creates the agent.

    Raises before anything runs when a secret is missing.
    """
    return {name: "${" + var + "}" for name, var in env_secret_vars(env_secrets, source).items()}


def validate_harbor_agent_kwargs(
    agent_kwargs: Mapping[str, object],
    *,
    agent_name: str | None,
    agent_import_path: str | None,
    has_mcp_servers: bool,
    registered_agent: bool = False,
) -> None:
    """Reject arguments Harbor already supplies to its agent factory, without printing values.

    A registered agent also has an import path, but callers can't set it or the model on the run.
    """
    # Harbor also accepts module:Class in the name field, except for its acp: registry shorthand.
    acp_shorthand = agent_name is not None and agent_name.startswith("acp:")
    imported = agent_import_path is not None or (agent_name is not None and ":" in agent_name and not acp_shorthand)
    reserved = {
        "extra_env": "Use env_vars for literal settings and env_secrets for credentials",
        "model_name": "Use agent_model_name or " + ("source.model_name" if imported else "source.model.name"),
        "logs_dir": "Harbor chooses a log directory for each trial",
        "cls": "Harbor binds the factory class automatically",
    }
    if has_mcp_servers:
        reserved["mcp_servers"] = "Declare servers only in mcp_servers or source.mcp_servers"
    if imported:
        reserved["import_path"] = "Use agent_import_path or source.import_path"
    else:
        reserved["name"] = "Use agent_name or source.name"
        if acp_shorthand:
            reserved["registry_spec"] = "Specify the registry entry after acp: in agent_name or source.name"
    if registered_agent:
        reserved["model_name"] = "Remove it and configure the model on the registered agent"
        reserved["import_path"] = "Remove it and select the registered agent in source.agent"
    for key, hint in reserved.items():
        if key in agent_kwargs:
            raise ValueError(f"agent_kwargs.{key} conflicts with an argument supplied by Harbor. {hint}.")


def validate_harbor_env(env_vars: Mapping[str, str], env_secrets: Mapping[str, object]) -> None:
    """Refuse ``env_vars`` Harbor would mishandle; shared by the SDK config, the job target and the run.

    ``env_vars`` are non-secret literals handed only to the agent.
    """
    overlap = sorted(set(env_vars) & set(env_secrets))
    if overlap:
        raise ValueError(f"{overlap} appear in both env_vars and env_secrets; name each variable once")
    for key, value in env_vars.items():
        # Harbor expands a `${NAME}` value from the process environment, which would forward the
        # job's environment into the agent.
        if "${" in value:
            raise ValueError(
                f"env_vars[{key!r}] looks like a ${{NAME}} template; env_vars are literals. "
                "Use env_secrets for values from the environment."
            )
        if HARBOR_SENSITIVE_ENV_KEY_RE.search(key):
            raise ValueError(
                f"env_vars[{key!r}]: Harbor treats keys containing KEY, SECRET, TOKEN (not TOKENS), PASSWORD, "
                "CREDENTIAL or AUTH (case-insensitive) as secrets: it masks them in config.json and scrubs their values "
                "from every trial file. A credential belongs in env_secrets. For a non-secret setting, pass it "
                "through agent_kwargs if the agent supports it, or use a key that doesn't match."
            )
    require_no_plaintext_credentials(env_vars, field="env_vars", alternative="env_secrets")


def warn_unscrubbed_secret_keys(env_secrets: Mapping[str, object]) -> None:
    """Warn about ``env_secrets`` keys Harbor won't scrub from trial files.

    Harbor redacts secret values from trial files only under keys matching its sensitive-key pattern.
    Not refused: some agents read a fixed variable name the caller can't rename.
    """
    for key in env_secrets:
        if not HARBOR_SENSITIVE_ENV_KEY_RE.search(key):
            logger.warning(
                "env_secrets[%r] doesn't contain KEY, SECRET, TOKEN (not TOKENS), PASSWORD, CREDENTIAL or AUTH, "
                "so Harbor won't scrub its value from trial logs. Rename it if the agent allows.",
                key,
            )
