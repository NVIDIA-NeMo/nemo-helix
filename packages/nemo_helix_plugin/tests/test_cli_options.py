# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Tests for the shared CLI option definitions.

The point of a shared ``--workspace`` option is that it cannot carry a literal
default -- that literal was the original bug, because it makes an omitted flag
indistinguishable from an explicit ``--workspace default``. These tests pin
that property, and that the two construction shapes behave identically.

They assert on *behavior* through a real Typer app rather than on
``OptionInfo`` internals. Typer stores the two shapes differently -- in the
``Annotated`` form the first string lands in ``OptionInfo.default`` and is
folded back into the flag names later -- so reading those attributes directly
reports something that looks broken but is not.
"""

from __future__ import annotations

import inspect
from collections.abc import Callable
from typing import Annotated

import pytest
import typer
from nemo_helix_plugin._spec_flags import kw
from nemo_helix_plugin.cli_options import (
    PAGINATION_PANEL,
    WORKSPACE_HELP,
    WORKSPACE_RESOLUTION,
    AllPagesOption,
    EntityOutputFormatOption,
    ListOutputFormatOption,
    PageOption,
    PageSizeOption,
    WorkspaceOption,
    page_option,
    page_size_option,
    workspace_help,
    workspace_option,
)
from typer.testing import CliRunner

runner = CliRunner()


def _app_using_alias() -> typer.Typer:
    """A hand-written command, the way plugin CLIs declare the flag."""
    app = typer.Typer()

    @app.command()
    def show(workspace: WorkspaceOption = None) -> None:
        typer.echo(repr(workspace))

    return app


def _app_using_factory() -> typer.Typer:
    """A programmatically-built command, the way the generated verbs do it."""
    app = typer.Typer()

    def show(**kwargs: object) -> None:
        typer.echo(repr(kwargs["workspace"]))

    setattr(
        show,
        "__signature__",
        inspect.Signature([kw("workspace", str | None, workspace_option())]),
    )
    app.command()(show)
    return app


@pytest.fixture(params=["alias", "factory"])
def app(request: pytest.FixtureRequest) -> typer.Typer:
    return _app_using_alias() if request.param == "alias" else _app_using_factory()


class TestWorkspaceOptionBehavior:
    """Both shapes must produce the same optional, default-free flag."""

    def test_omitted_flag_is_none_not_a_literal(self, app: typer.Typer) -> None:
        """The whole point: an omitted flag is distinguishable from an explicit one."""
        result = runner.invoke(app, [])
        assert result.exit_code == 0, result.output
        assert result.output.strip() == "None"

    def test_long_flag(self, app: typer.Typer) -> None:
        result = runner.invoke(app, ["--workspace", "team-a"])
        assert result.exit_code == 0, result.output
        assert result.output.strip() == "'team-a'"

    def test_short_flag(self, app: typer.Typer) -> None:
        result = runner.invoke(app, ["-w", "team-b"])
        assert result.exit_code == 0, result.output
        assert result.output.strip() == "'team-b'"

    def test_explicit_default_is_still_distinguishable(self, app: typer.Typer) -> None:
        """`--workspace default` must arrive as a value, not as "unset"."""
        result = runner.invoke(app, ["--workspace", "default"])
        assert result.exit_code == 0, result.output
        assert result.output.strip() == "'default'"

    def test_help_does_not_advertise_a_literal_default(self, app: typer.Typer) -> None:
        result = runner.invoke(app, ["--help"])
        assert result.exit_code == 0, result.output
        assert "[default: default]" not in result.output


class TestWorkspaceHelpText:
    def test_help_documents_the_resolution_order(self) -> None:
        assert WORKSPACE_RESOLUTION in WORKSPACE_HELP

    def test_env_outranks_the_configured_workspace(self) -> None:
        """Guard the precedence that has been documented backwards before.

        $NHX_WORKSPACE beats the context's configured workspace, because the
        SDK ``Config`` treats the env var as an override of the configured
        value (see ``Config.resolve``).
        """
        env_at = WORKSPACE_RESOLUTION.index("NHX_WORKSPACE")
        context_at = WORKSPACE_RESOLUTION.index("active CLI context")
        assert env_at < context_at, WORKSPACE_RESOLUTION

    def test_per_command_help_keeps_one_resolution_order(self) -> None:
        composed = workspace_help("Workspace path segment used in the submit URL.")
        assert composed.startswith("Workspace path segment used in the submit URL.")
        assert composed.endswith(WORKSPACE_RESOLUTION)

    def test_factory_help_override_reaches_the_cli(self) -> None:
        app = typer.Typer()

        def show(**kwargs: object) -> None:  # pragma: no cover - help only
            pass

        setattr(
            show,
            "__signature__",
            inspect.Signature([kw("workspace", str | None, workspace_option(help=workspace_help("Custom lead.")))]),
        )
        app.command()(show)

        result = runner.invoke(app, ["--help"])
        assert result.exit_code == 0, result.output
        assert "Custom lead." in result.output


def _app_with_list_format() -> typer.Typer:
    app = typer.Typer()

    @app.command()
    def show(output_format: ListOutputFormatOption = None) -> None:
        typer.echo(repr(output_format))

    return app


class TestOutputFormatOptions:
    """Plugin and core commands must accept the same format flags and values."""

    def test_omitted_flag_is_none_so_the_global_preference_applies(self) -> None:
        result = runner.invoke(_app_with_list_format(), [])
        assert result.exit_code == 0, result.output
        assert result.output.strip() == "None"

    @pytest.mark.parametrize("flag", ["--output-format", "--output", "-f"])
    def test_every_standard_flag_name(self, flag: str) -> None:
        result = runner.invoke(_app_with_list_format(), [flag, "json"])
        assert result.exit_code == 0, result.output
        assert result.output.strip() == "'json'"

    @pytest.mark.parametrize("value", ["table", "json", "yaml", "markdown", "csv", "raw", "code"])
    def test_list_formats(self, value: str) -> None:
        result = runner.invoke(_app_with_list_format(), ["-f", value])
        assert result.exit_code == 0, result.output
        assert result.output.strip() == repr(value)

    @pytest.mark.parametrize("flag", ["--format", "-o"])
    def test_nonstandard_flag_names_are_rejected(self, flag: str) -> None:
        result = runner.invoke(_app_with_list_format(), [flag, "json"])
        assert result.exit_code == 2

    def test_entity_format_rejects_table(self) -> None:
        app = typer.Typer()

        @app.command()
        def show(output_format: EntityOutputFormatOption = None) -> None:  # pragma: no cover - rejected before call
            typer.echo(repr(output_format))

        result = runner.invoke(app, ["-f", "table"])
        assert result.exit_code == 2


def _app_with_pagination() -> typer.Typer:
    app = typer.Typer()

    @app.command()
    def show(page: PageOption = None, all_pages: AllPagesOption = False) -> None:
        typer.echo(f"page={page} all_pages={all_pages}")

    return app


def _app_with_default_page() -> typer.Typer:
    """A command whose ``--page`` defaults to 1, as some plugin lists do."""
    app = typer.Typer()

    @app.command()
    def show(page: Annotated[int, page_option()] = 1, all_pages: AllPagesOption = False) -> None:
        typer.echo(f"page={page} all_pages={all_pages}")

    return app


class TestPageWithAllPages:
    """``--all-pages`` starts at page 1, so an explicit ``--page`` with it would silently drop earlier pages."""

    @pytest.mark.parametrize(
        "args", [["--page", "2", "--all-pages"], ["--all-pages", "--page", "2"], ["--page", "1", "--all-pages"]]
    )
    def test_explicit_page_with_all_pages_is_a_usage_error(self, args: list[str]) -> None:
        result = runner.invoke(_app_with_pagination(), args)
        assert result.exit_code == 2, result.output
        assert "--page" in result.output
        assert "can't be combined with --all-pages" in result.output

    def test_explicit_page_is_rejected_even_when_it_has_a_default(self) -> None:
        result = runner.invoke(_app_with_default_page(), ["--all-pages", "--page", "3"])
        assert result.exit_code == 2, result.output

    @pytest.mark.parametrize(
        ("app_factory", "args", "expected"),
        [
            (_app_with_pagination, ["--page", "2"], "page=2 all_pages=False"),
            (_app_with_pagination, ["--all-pages"], "page=None all_pages=True"),
            (_app_with_pagination, [], "page=None all_pages=False"),
            (_app_with_default_page, ["--all-pages"], "page=1 all_pages=True"),
        ],
    )
    def test_either_option_alone_is_accepted(
        self, app_factory: Callable[[], typer.Typer], args: list[str], expected: str
    ) -> None:
        result = runner.invoke(app_factory(), args)
        assert result.exit_code == 0, result.output
        assert result.output.strip() == expected


class TestPaginationPanel:
    """List help shows --page, --page-size and --all-pages together, whichever shape a command uses."""

    def test_shared_options_and_factories_share_one_panel(self) -> None:
        app = typer.Typer(add_completion=False)

        @app.command()
        def show(
            page: PageOption = None,
            page_size: PageSizeOption = None,
            all_pages: AllPagesOption = False,
            custom_page: Annotated[int, page_option(help="Custom.", min=1)] = 1,
            custom_page_size: Annotated[int, page_size_option(help="Custom.", min=1, max=10)] = 5,
        ) -> None:  # pragma: no cover - only inspected
            pass

        params = typer.main.get_command(app).params
        assert {param.name: getattr(param, "rich_help_panel", None) for param in params} == {
            "page": PAGINATION_PANEL,
            "page_size": PAGINATION_PANEL,
            "all_pages": PAGINATION_PANEL,
            "custom_page": PAGINATION_PANEL,
            "custom_page_size": PAGINATION_PANEL,
        }

    def test_page_size_factory_keeps_its_bounds(self) -> None:
        app = typer.Typer()

        @app.command()
        def show(page_size: Annotated[int, page_size_option(min=1, max=10)] = 5) -> None:
            typer.echo(page_size)

        assert runner.invoke(app, ["--page-size", "10"]).output.strip() == "10"
        assert runner.invoke(app, ["--page-size", "11"]).exit_code == 2
