# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Base customization contributor.

Both the unsloth and automodel contributors implement the same
``get_routers`` / ``get_cli`` shape, differing only
in a handful of class-level values. This base collapses that; each backend's
``contributor.py`` keeps a small subclass at the entry-point path
(``nemo_<svc>_plugin.contributor:<Svc>Contributor``).
"""

from __future__ import annotations

from typing import Any, Callable, ClassVar

import typer
from nemo_helix_plugin.authz import AuthzScope
from nemo_helix_plugin.customization_contributor import (
    CustomizationCLISummary,
    CustomizationContributorSDKResources,
)
from nemo_helix_plugin.jobs.api_factory import JobRouteOption
from nemo_helix_plugin.jobs.routes import add_job_routes
from nemo_helix_plugin.service import RouterSpec
from nhx.customization_common.service.platform_client import CUSTOMIZATION_JOB_SOURCE

#: Spec marker of Automodel LoRA merge jobs. They share the customization job source with training jobs.
MERGE_JOB_DISCRIMINATOR = "automodel-merge"


class BaseContributor:
    """Registers a backend's routes/CLI/authz under the customization router."""

    #: Backend route segment / contributor key (e.g. ``"unsloth"``).
    name: ClassVar[str]
    #: The backend's ``NemoJob`` subclass.
    job_cls: ClassVar[type[Any]]
    #: ``nemo customization <name>`` Typer help text.
    cli_help: ClassVar[str]
    #: Short summary the router adds to ``nemo customization --help``.
    cli_summary: ClassVar[CustomizationCLISummary | None] = None
    #: Description for the jobs ``RouterSpec``.
    jobs_router_description: ClassVar[str]
    #: Platform services the backend's container submit flow depends on.
    dependencies: ClassVar[list[str]] = ["entities", "auth", "jobs", "secrets", "files", "models"]

    @staticmethod
    def generate_job_name() -> str:
        """Generate a unique job name. Overridden per backend."""
        raise NotImplementedError

    def apply_cli_overrides(self, app: typer.Typer) -> None:
        """Apply backend-specific submit CLI overrides. Overridden per backend."""
        raise NotImplementedError

    @property
    def _title(self) -> str:
        return self.name.capitalize()

    def _get_config(self) -> Any:
        """Return the backend plugin config. Overridden per backend."""
        raise NotImplementedError

    def get_routers(self) -> list[RouterSpec]:
        """``add_job_routes`` for the backend job collection.

        The job collection's permissions (``customization.<name>.jobs.*``) are
        stamped onto the factory routes via the ``customization``
        :class:`AuthzScope` (scope ``customization``, permission namespace
        deepened to ``customization.<name>.jobs``).

        Backend health is not exposed per contributor — the customization router
        reports a single ``/apis/customization/v2/healthz`` that enumerates the
        registered contributors.
        """
        config = self._get_config()

        jobs_router = add_job_routes(
            self.job_cls,
            service_name=CUSTOMIZATION_JOB_SOURCE,
            generate_job_name=self.generate_job_name,
            route_options=[
                JobRouteOption.CORE,
                JobRouteOption.PAUSE_RESUME,
                JobRouteOption.RERUN,
                JobRouteOption.DRY_RUN,
            ],
            default_profile=config.default_training_execution_profile,
            authz=AuthzScope("customization").child(self.name, "jobs"),
            # A training route must not get, cancel, delete or rerun a merge job: the caller may hold
            # this backend's job permissions but not the merge ones.
            excluded_job_discriminator=MERGE_JOB_DISCRIMINATOR,
        )

        return [
            RouterSpec(
                router=jobs_router,
                prefix="/v2/workspaces/{workspace}",
                tag=f"{self._title} Jobs",
                description=self.jobs_router_description,
            ),
        ]

    def get_cli(self) -> typer.Typer:
        """Compose submit/explain verbs, then apply backend-specific overrides."""
        from nemo_helix_plugin.commands import (
            _add_explain_command,
            _add_submit_command,
        )
        from nemo_helix_plugin.scheduler import NemoJobScheduler
        from nhx.customization_common.cli.renderer import CustomizationSubmitRenderer

        app = typer.Typer(name=self.name, help=self.cli_help, no_args_is_help=True)
        scheduler = NemoJobScheduler()
        _add_submit_command(app, self.job_cls, scheduler, renderer_cls=CustomizationSubmitRenderer, as_callback=True)
        _add_explain_command(app, self.job_cls, scheduler)
        self.apply_cli_overrides(app)
        return app

    def get_cli_summary(self) -> CustomizationCLISummary | None:
        """Return the backend's summary for the ``nemo customization --help`` overview."""
        return type(self).cli_summary

    def get_sdk_resources(self) -> CustomizationContributorSDKResources | None:
        """Return SDK resource classes for ``client.customization.<name>``.

        Overridden per backend to supply the sync/async ``<Svc>Customization``
        classes (the customization hub composes them). Defaults to ``None`` for a
        backend with no Python SDK surface.
        """
        return None


# Re-exported so subclasses can annotate their override signatures if desired.
GenerateJobName = Callable[[], str]
