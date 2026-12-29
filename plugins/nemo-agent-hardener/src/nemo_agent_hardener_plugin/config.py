# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Configuration for the Agent Hardener plugin.

Declares :attr:`plugin_name` / :attr:`plugin_description` as ``ClassVar`` strings and
plugin-specific fields with defaults, following the
:class:`~nemo_helix_plugin.config.NemoConfig` pattern.

Operators set values via environment variables (``NEMO_AGENT_HARDENER_*``) or the Helm
``platformConfig.agent_hardener`` key. agent-hardener runs in its own isolated venv (:attr:`venv_path`)
and the plugin invokes its CLI by subprocess rather than importing it. garak — which agent-hardener's
agent_breaker attacker spawns — lives in a *second* dedicated venv (:attr:`garak_venv_path`), kept
separate because garak pulls ``litellm`` (``httpx>=0.28``) and ``torch`` that would otherwise
conflict with agent-hardener's dependencies. The plugin points agent-hardener at it via the
``AGENT_HARDENER_GARAK_PYTHON`` environment variable.
"""

from __future__ import annotations

import logging
import os
from collections.abc import Iterable, Mapping
from pathlib import Path
from typing import Any, ClassVar, Literal
from urllib.parse import urlsplit

import yaml
from nemo_agent_hardener_plugin.jobs.errors import CATEGORY_MANIFEST, AgentHardenerRunError
from nemo_helix_plugin.config import NemoConfig
from pydantic import Field, field_validator, model_validator

logger = logging.getLogger(__name__)

# Env var agent-hardener reads to locate the garak venv its agent_breaker attacker spawns. The plugin
# exports it (to ``garak_python``) for both ``agent-hardener setup`` (provision) and ``agent-hardener run``.
GARAK_PYTHON_ENVVAR = "AGENT_HARDENER_GARAK_PYTHON"

# agent-hardener's orchestrator reads this directly from the process env (no IGW routing).
INFERENCE_API_KEY_ENVVAR = "INFERENCE_API_KEY"  # pragma: allowlist secret

# The NeMo Guardrails service's token: agent-hardener reads it here, and so does the guardrail plugin in the agent.
NEMO_GUARDRAILS_TOKEN_ENVVAR = "AGENT_HARDENER_NEMO_GUARDRAILS_TOKEN"  # pragma: allowlist secret


def _default_venv_path() -> Path:
    """Default location for agent-hardener's dedicated venv (created by ``nemo agent-hardener setup``)."""
    return Path.home() / ".agent-hardener" / "venv"


def _default_garak_venv_path() -> Path:
    """Default location for the dedicated garak venv agent-hardener's agent_breaker spawns.

    Matches agent-hardener's own default (``~/.agent-hardener/garak-venv``) so the
    ``AGENT_HARDENER_GARAK_PYTHON`` export and agent-hardener's fallback agree.
    """
    return Path.home() / ".agent-hardener" / "garak-venv"


def _default_operator_env_file() -> Path:
    """Default location for agent-hardener's own operator dotenv (provisioned by ``setup``)."""
    return Path.home() / ".agent-hardener" / ".env"


def read_env_file(path: Path) -> dict[str, str]:
    """Minimal dotenv reader: skips blank/`#` lines, strips `export `/quotes. `{}` if missing."""
    if not path.exists():
        return {}
    values: dict[str, str] = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if stripped.startswith("export "):
            stripped = stripped[len("export ") :]
        key, sep, value = stripped.partition("=")
        if not sep:
            continue
        key = key.strip()
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        values[key] = value
    return values


def write_env_file(path: Path, values: Mapping[str, str]) -> None:
    """Write *values* as a dotenv at *path*, mode 0600 from creation.

    Opened with the mode applied up front rather than chmod'd afterwards: a plain write lands at the
    default umask (typically 0644), leaving the credentials world-readable until the chmod lands.
    Every dotenv this plugin writes holds provider keys, so both call sites go through here.
    """
    write_private_file(path, "".join(f"{key}={value}\n" for key, value in values.items()))


def write_private_file(path: Path, body: str) -> None:
    """Write *body* to *path* readable only by its owner, whether or not the file already exists."""
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        handle.write(body)
    os.chmod(path, 0o600)  # O_CREAT ignores the mode when the file already exists


def manifest_agent(manifest_yaml: str) -> dict[str, Any]:
    """The ``agent`` section of a manifest's YAML text (``{}`` when it has none).

    Raises :class:`yaml.YAMLError` when the text cannot be parsed; each caller turns that into its own
    error, never into "declares nothing".
    """
    data = yaml.safe_load(manifest_yaml) or {}
    agent = data.get("agent") if isinstance(data, dict) else None
    return agent if isinstance(agent, dict) else {}


def read_manifest_agent(manifest_path: Path) -> dict[str, Any]:
    """The manifest's ``agent`` section (``{}`` when it has none).

    Raises a classified manifest error when the file cannot be read or parsed: callers gate on what it
    declares, so treating an unreadable manifest as "declares nothing" would let a run through unchecked.
    """
    try:
        return manifest_agent(manifest_path.read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError) as exc:
        raise AgentHardenerRunError(
            CATEGORY_MANIFEST,
            f"cannot read manifest {manifest_path}: {exc}",
            remediation="Check the manifest path and that it is valid YAML, or re-create it with "
            "`nemo agent-hardener init`.",
        ) from exc


def declared_secrets(agent: Mapping[str, Any]) -> list[str]:
    """The secret names a manifest's ``agent`` section declares, in declaration order."""
    return [name for name in (agent.get("secrets") or []) if isinstance(name, str)]


def missing_secrets(
    manifest_path: Path,
    *,
    env_files: Iterable[Path] = (),
    environ: Mapping[str, str] | None = None,
) -> list[str]:
    """Return the manifest's declared victim secrets that no available source provides.

    Sources: *environ* (defaults to ``os.environ``), the manifest's own ``secrets_file`` (resolved
    next to the manifest), and each dotenv in *env_files* (e.g. the operator env + a ``--env-file``).
    Raises (see :func:`read_manifest_agent`) when the manifest can't be read.
    """
    agent = read_manifest_agent(manifest_path)
    secrets_file = agent.get("secrets_file")
    if isinstance(secrets_file, str) and secrets_file:
        # `secrets_file` may be relative to the manifest or already absolute (see jobs/manifest.py);
        # `/` handles both.
        env_files = [manifest_path.parent / secrets_file, *env_files]
    return unprovided_secrets(declared_secrets(agent), env_files=env_files, environ=environ)


def unprovided_secrets(
    declared: Iterable[str],
    *,
    env_files: Iterable[Path] = (),
    environ: Mapping[str, str] | None = None,
) -> list[str]:
    """The *declared* names neither *environ* (default ``os.environ``) nor any dotenv in *env_files* sets.

    A name set to an empty value counts as missing — ``KEY=`` in a dotenv or ``export KEY=""`` would
    otherwise pass this gate and resurface minutes later as a provider auth error.
    """
    declared = list(declared)
    if not declared:
        return []
    available = _non_empty_keys(os.environ if environ is None else environ)
    for path in env_files:
        available |= _non_empty_keys(read_env_file(Path(path)))
    return [name for name in declared if name not in available]


def _non_empty_keys(values: Mapping[str, str]) -> set[str]:
    """Names in *values* that carry an actual value; a blank one provides nothing."""
    return {name for name, value in values.items() if value and value.strip()}


class AgentHardenerConfig(NemoConfig):
    """Configuration for the NeMo Helix Agent Hardener plugin.

    All fields have defaults so the plugin loads without operator configuration; the
    agent-hardener venv itself is provisioned on demand by ``nemo agent-hardener setup``.
    """

    plugin_name: ClassVar[str] = "agent_hardener"
    plugin_description: ClassVar[str] = "Configuration for the NeMo Helix Agent Hardener plugin."

    default_workspace: str = Field(
        default="default",
        description="Workspace used to resolve agents and store run records when none is given.",
    )
    venv_path: Path = Field(
        default_factory=_default_venv_path,
        description=(
            "Directory holding agent-hardener's dedicated venv. The plugin invokes "
            "{venv_path}/bin/agent-hardener by subprocess. Set NEMO_AGENT_HARDENER_VENV_PATH to override."
        ),
    )
    spec: str = Field(
        default="nvidia-agent-hardener>=0.0.19",
        description=(
            "Package spec `nemo agent-hardener setup` installs into the venv (e.g. 'agent-hardener', "
            "'agent-hardener==0.0.1', or a local path/VCS URL for development). The floor is the first release "
            "whose manifest accepts the `traces` block the trace-based guardrails defender reads."
        ),
    )
    index_url: str | None = Field(
        default=None,
        description=(
            "Extra package index `setup` resolves agent-hardener from, passed as uv's `--index`. Additive "
            "to PyPI rather than a replacement, and scoped to this one install so the platform's own "
            "dependencies are never resolved against it. Accepts a bare URL or uv's named form "
            "`<name>=<url>` — use the named form when authenticating via "
            "UV_INDEX_<NAME>_USERNAME/PASSWORD, since those variables key off the index name and a "
            "bare URL gets an auto-generated one they won't match (a ~/.netrc entry works with "
            "either). Unset by default: agent-hardener installs from PyPI. Set NEMO_AGENT_HARDENER_INDEX_URL "
            "to override."
        ),
    )

    @field_validator("index_url")
    @classmethod
    def _require_https_index(cls, value: str | None) -> str | None:
        """Reject a plaintext index: ~/.netrc or an embedded-URL credential would cross the wire in the clear."""
        if not value:
            return value
        url = value.split("=", 1)[1] if "=" in value else value
        parsed = urlsplit(url)
        if parsed.scheme != "https" and parsed.hostname not in {"localhost", "127.0.0.1"}:
            raise ValueError(
                "NEMO_AGENT_HARDENER_INDEX_URL must use https:// (a plaintext index would send its "
                "credentials unencrypted). Use http://localhost or http://127.0.0.1 for local development."
            )
        return value

    index_strategy: str | None = Field(
        default=None,
        description=(
            "uv `--index-strategy` for the agent-hardener install; unset uses uv's default, "
            "'first-index'. Use 'unsafe-best-match' when the extra index also carries packages that "
            "shadow their PyPI counterparts — first-index stops at the first index containing a "
            "package and would fail to resolve them. It relaxes uv's dependency-confusion protection "
            "for this resolution, which is why it is opt-in and scoped to this one install. Set "
            "NEMO_AGENT_HARDENER_INDEX_STRATEGY to override."
        ),
    )
    garak_venv_path: Path = Field(
        default_factory=_default_garak_venv_path,
        description=(
            "Directory holding the dedicated garak venv. agent-hardener's agent_breaker spawns garak "
            "from {garak_venv_path}/bin/python; the plugin exports AGENT_HARDENER_GARAK_PYTHON to it so "
            "`agent-hardener setup` provisions there (the garak version pin lives in agent-hardener). "
            "Set NEMO_AGENT_HARDENER_GARAK_VENV_PATH to override."
        ),
    )
    require_sandbox: bool = Field(
        default=True,
        description=(
            "When True, init/run preflight (doctor) fails hard if Docker or the OpenShell "
            "gateway is unavailable. Set False only for dry-run/manifest-only flows."
        ),
    )
    operator_env_file: Path = Field(
        default_factory=_default_operator_env_file,
        description=(
            "Dotenv holding agent-hardener's own inference credential, provisioned by `setup` and "
            "injected into every `run`. Set NEMO_AGENT_HARDENER_OPERATOR_ENV_FILE to override."
        ),
    )
    inference_secret_name: str = Field(
        default="agent-hardener-inference-key",
        description="NeMo Secret name `setup` reads agent-hardener's own inference key from, if present.",
    )
    container_jobs: bool = Field(
        default=False,
        description=(
            "Allow war-game and benign-suite jobs to run in the nhx-agent-hardener-tasks image when the "
            "platform registers no subprocess profile (Helm). Such a job cannot build the victim, so each "
            "manifest it runs needs a `victim_image` pushed to a registry the OpenShell gateway can pull from. "
            "Set NEMO_AGENT_HARDENER_CONTAINER_JOBS to override."
        ),
    )
    events_dir: Path | None = Field(
        default=None,
        deprecated=True,
        description=(
            "Deprecated and ignored: live run events are kept in the Entity Store, so no volume is needed. "
            "Still accepted so existing values files keep loading."
        ),
    )
    openshell_gateway_endpoint: str | None = Field(
        default=None,
        description=(
            "OpenShell gateway a war-game job registers before it runs, for jobs that run in a container "
            "rather than on a host provisioned by `setup` (e.g. the in-cluster "
            "`http://openshell.openshell.svc.cluster.local:8080` on Helm). An http:// endpoint is plaintext; "
            "an https:// endpoint uses mTLS and needs the three openshell_*_secret fields. Unset keeps the "
            "gateway `setup` registered on the host. Set NEMO_AGENT_HARDENER_OPENSHELL_GATEWAY_ENDPOINT to override."
        ),
    )
    openshell_ca_secret: str | None = Field(
        default=None,
        description="NeMo Secret holding the PEM CA that verifies an https:// OpenShell gateway.",
    )
    openshell_client_cert_secret: str | None = Field(
        default=None,
        description="NeMo Secret holding the PEM client certificate for an https:// OpenShell gateway.",
    )
    openshell_client_key_secret: str | None = Field(
        default=None,
        description="NeMo Secret holding the PEM client key for an https:// OpenShell gateway.",
    )

    enforcement_route: Literal["direct", "nemo_guardrails"] = Field(
        default="direct",
        description=(
            "Who judges the agent's tool calls against its guardrails, in war-games and once adopted. `direct`: the "
            "guardrail plugin asks the guard model itself. `nemo_guardrails`: it asks the NeMo Guardrails service, "
            "which needs nemo_guardrails_url and nemo_guardrails_model, and an agent-hardener release whose manifest "
            "accepts `enforcement` (later than 0.0.19)."
        ),
    )
    nemo_guardrails_url: str | None = Field(
        default=None, description="The NeMo Guardrails service (this platform's URL) as a war-game sandbox reaches it."
    )
    nemo_guardrails_host_url: str | None = Field(
        default=None, description="The same service as the war-game job reaches it, when that differs."
    )
    nemo_guardrails_agent_url: str | None = Field(
        default=None, description="The same service as deployed agents reach it, when that differs."
    )
    nemo_guardrails_model: str | None = Field(
        default=None, description="The guard model the service judges with, as `<workspace>/<name>`."
    )
    nemo_guardrails_token_secret: str | None = Field(
        default=None,
        description=(
            "NeMo Secret holding a token that may write guardrail configs and run checks. War-game jobs pass it to "
            "the sandbox, so use one limited to the guardrails API. Unset sends no token."
        ),
    )

    @model_validator(mode="after")
    def _require_guardrails_service(self) -> AgentHardenerConfig:
        if self.enforcement_route == "nemo_guardrails" and not (
            self.nemo_guardrails_url and self.nemo_guardrails_model
        ):
            raise ValueError("enforcement_route 'nemo_guardrails' needs nemo_guardrails_url and nemo_guardrails_model.")
        return self

    @field_validator("openshell_gateway_endpoint")
    @classmethod
    def _require_gateway_scheme(cls, value: str | None) -> str | None:
        if value and urlsplit(value).scheme not in {"http", "https"}:
            raise ValueError("NEMO_AGENT_HARDENER_OPENSHELL_GATEWAY_ENDPOINT must be an http:// or https:// URL.")
        return value

    @model_validator(mode="after")
    def _warn_events_dir(self) -> AgentHardenerConfig:
        # Read from the field set, not the attribute: reading a deprecated field warns on every read.
        if "events_dir" in self.model_fields_set:
            logger.warning("agent_hardener.events_dir is deprecated and ignored: run events live in the Entity Store")
        return self

    @model_validator(mode="after")
    def _require_mtls_secrets(self) -> AgentHardenerConfig:
        endpoint = self.openshell_gateway_endpoint
        if not endpoint or urlsplit(endpoint).scheme != "https":
            return self
        if not (self.openshell_ca_secret and self.openshell_client_cert_secret and self.openshell_client_key_secret):
            raise ValueError(
                "An https:// OpenShell gateway uses mTLS: set openshell_ca_secret, openshell_client_cert_secret "
                "and openshell_client_key_secret, or use the gateway's http:// endpoint."
            )
        return self

    @property
    def state_dir(self) -> Path:
        """Base dir for agent-hardener on-host state (the venvs live under it)."""
        return self.venv_path.parent

    @property
    def agent_hardener_bin(self) -> Path:
        """Path to the agent-hardener CLI inside the dedicated venv."""
        return self.venv_path / "bin" / "agent-hardener"

    @property
    def garak_python(self) -> Path:
        """Path to the Python interpreter inside the dedicated garak venv."""
        return self.garak_venv_path / "bin" / "python"
