# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Runtime settings the Studio service hands to the Studio UI.

Each entry names a setting the UI reads (by its Vite env var name, such as
`VITE_PLATFORM_BASE_URL`) and where its value comes from. At startup the
service resolves every entry and writes the results into the UI's index.html
as a JSON block (see `static_files.render_runtime_config`); the UI reads that
block in place of its build-time env. The built JavaScript is never modified.

To add a setting, add an entry below. No change to the Vite env files is
needed; local development keeps reading `.env.dev.local`.

Each entry has exactly one source: `config_path` for a path in global
settings, `field_path` for a value derived by StudioConfig, or `env_var` for a
process environment variable the platform sets outside its configuration,
such as the code revision.

The config_path uses dot notation to traverse nested config objects:
- "studio.platform_base_url" -> global_settings.studio.platform_base_url
"""

from dataclasses import dataclass


@dataclass
class EnvMapping:
    """Mapping from a UI setting to a global_settings path or process env var."""

    key: str
    """The setting's name as the UI reads it (e.g., 'VITE_PLATFORM_BASE_URL')"""

    config_path: str = ""
    """Dot-notation path to the value in global_settings (e.g., 'studio.platform_base_url')"""

    default: str = ""
    """Default value if the source has no value"""

    env_var: str = ""
    """Process environment variable to read instead of global_settings (e.g., 'NHX_CODE_REVISION')"""

    field_path: str = ""
    """Dot-notation path on StudioConfig for a derived value"""

    browser: bool = True
    """Whether the UI reads this setting. Settings only the service uses (such as URLs that
    feed the Content-Security-Policy) stay out of the page, which any visitor can read."""

    def __post_init__(self) -> None:
        if sum(bool(source) for source in (self.config_path, self.field_path, self.env_var)) != 1:
            raise ValueError(f"{self.key}: set exactly one of config_path, field_path, or env_var")


# Define all environment variable mappings here
# Each entry maps a UI setting to a global_settings attribute
ENV_MAPPINGS: list[EnvMapping] = [
    EnvMapping(
        key="VITE_PLATFORM_BASE_URL",
        config_path="studio.platform_base_url",
    ),
    EnvMapping(key="VITE_APP_ENV", config_path="studio.app_env", default="production"),
    EnvMapping(key="VITE_PLATFORM_RUNTIME", config_path="platform.runtime", default="docker"),
    EnvMapping(key="VITE_AUTH_AUTHORITY", config_path="auth.oidc.issuer"),
    EnvMapping(key="VITE_AUTH_CLIENT_ID", field_path="oidc_client.client_id"),
    EnvMapping(
        key="VITE_AUTH_BEARER_TOKEN_SOURCE",
        field_path="oidc_bearer_token_source",
    ),
    EnvMapping(key="VITE_AUTH_SCOPES", config_path="auth.oidc.public_client.default_scopes"),
    EnvMapping(key="VITE_AUTH_SCOPE_PREFIX", config_path="auth.oidc.public_client.scope_prefix"),
    EnvMapping(key="VITE_DATA_STORE_MICROSERVICE_URL", config_path="studio.data_store_url", browser=False),
    EnvMapping(key="VITE_DEFAULT_MODEL", config_path="studio.default_model"),
    EnvMapping(
        key="VITE_NIM_PROXY_MICROSERVICE_INTERNAL_URL", config_path="studio.nim_proxy_internal_url", browser=False
    ),
    EnvMapping(key="VITE_NIM_PROXY_MICROSERVICE_URL", config_path="studio.nim_proxy_url", browser=False),
    EnvMapping(key="VITE_OTEL_COLLECTOR_URL", config_path="studio.otel.collector_url", browser=False),
    EnvMapping(key="VITE_OTEL_SERVICE_NAME", config_path="studio.otel.service_name", default="nemo-studio-ui"),
    EnvMapping(key="VITE_SANDBOX_ENABLED", config_path="studio.sandbox_enabled"),
    EnvMapping(key="VITE_STUDIO_FLYWHEEL_ENABLED", config_path="studio.flywheel_enabled"),
    EnvMapping(key="VITE_TELEMETRY_ENABLED", config_path="studio.telemetry_enabled", default="false"),
    # The platform's code revision, which the API image sets at runtime (see
    # nhx.platform_runner.version.get_revision). Injecting it here instead of at
    # build time keeps the Studio UI build independent of the commit, so it caches.
    EnvMapping(key="VITE_VERSION_SHA", env_var="NHX_CODE_REVISION"),
    # Feature Flags (VITE_FF_* prefix)
    EnvMapping(
        key="VITE_FF_AGENT_CONTAINER_DEPLOYMENTS_ENABLED",
        config_path="studio.feature_flags.agent_container_deployments_enabled",
        default="true",
    ),
    EnvMapping(
        key="VITE_FF_AGENT_OPTIMIZATIONS_ENABLED",
        config_path="studio.feature_flags.agent_optimizations_enabled",
        default="true",
    ),
    EnvMapping(
        key="VITE_FF_AGENT_OPTIMIZATION_FORM_ENABLED",
        config_path="studio.feature_flags.agent_optimization_form_enabled",
        default="true",
    ),
    EnvMapping(
        key="VITE_FF_ANONYMIZER_ENABLED",
        config_path="studio.feature_flags.anonymizer_enabled",
        default="true",
    ),
    EnvMapping(
        key="VITE_FF_ASSISTANT_STUDIO_ENABLED",
        config_path="studio.feature_flags.assistant_studio_enabled",
        default="false",
    ),
    EnvMapping(
        key="VITE_FF_COMMAND_PALETTE_ENABLED",
        config_path="studio.feature_flags.command_palette_enabled",
        default="false",
    ),
    EnvMapping(
        key="VITE_FF_CUSTOMIZER_ENABLED",
        config_path="studio.feature_flags.customizer_enabled",
        default="true",
    ),
    EnvMapping(
        key="VITE_FF_DASHBOARD_SANDBOX_ENABLED",
        config_path="studio.feature_flags.dashboard_sandbox_enabled",
        default="true",
    ),
    EnvMapping(
        key="VITE_FF_DATA_VIEW_LAYOUT_TOGGLE_ENABLED",
        config_path="studio.feature_flags.data_view_layout_toggle_enabled",
        default="false",
    ),
    EnvMapping(
        key="VITE_FF_EVALS_BENCHMARKS_ENABLED",
        config_path="studio.feature_flags.evals_benchmarks_enabled",
        default="false",
    ),
    EnvMapping(
        key="VITE_FF_EVALS_ENABLED",
        config_path="studio.feature_flags.evals_enabled",
        default="true",
    ),
    EnvMapping(
        key="VITE_FF_EXPERIMENT",
        config_path="studio.feature_flags.experiment",
        default="true",
    ),
    EnvMapping(
        key="VITE_FF_FLAG_OVERRIDES_ENABLED",
        config_path="studio.feature_flags.flag_overrides_enabled",
        default="false",
    ),
    EnvMapping(
        key="VITE_FF_GIT_AGENTS_ENABLED",
        config_path="studio.feature_flags.git_agents_enabled",
        default="false",
    ),
    EnvMapping(
        key="VITE_FF_GUARDRAILS_ENABLED",
        config_path="studio.feature_flags.guardrails_enabled",
        default="false",
    ),
    EnvMapping(key="VITE_FF_INTAKE_ENABLED", config_path="studio.feature_flags.intake_enabled", default="true"),
    EnvMapping(key="VITE_FF_MEMBERS_ENABLED", config_path="studio.feature_flags.members_enabled", default="true"),
    EnvMapping(
        key="VITE_FF_MODEL_DETAILS_ENABLED",
        config_path="studio.feature_flags.model_details_enabled",
        default="false",
    ),
    EnvMapping(
        key="VITE_FF_MODEL_EVALUATION_FORM_ENABLED",
        config_path="studio.feature_flags.model_evaluation_form_enabled",
        default="true",
    ),
    EnvMapping(
        key="VITE_FF_MONITOR_ENABLED",
        config_path="studio.feature_flags.monitor_enabled",
        default="false",
    ),
    EnvMapping(
        key="VITE_FF_OPTIMIZER_ENABLED",
        config_path="studio.feature_flags.optimizer_enabled",
        default="true",
    ),
    EnvMapping(
        key="VITE_FF_PERSONA_TEST_SETS_ENABLED",
        config_path="studio.feature_flags.persona_test_sets_enabled",
        default="false",
    ),
    EnvMapping(
        key="VITE_FF_TASKSETS_ENABLED",
        config_path="studio.feature_flags.tasksets_enabled",
        default="false",
    ),
]
