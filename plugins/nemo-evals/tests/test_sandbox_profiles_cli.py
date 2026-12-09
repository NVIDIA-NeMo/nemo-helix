# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""``nemo evals sandbox-profiles list``, driven over a recording ``httpx.MockTransport``.

The command runs against a stand-in ``nemo`` CLI state, so each test pins the request it sent and what it
printed.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import TypeVar

import httpx
import pytest
import typer
import yaml
from click.testing import Result
from nemo_evals.api.sandbox_profile_schemas import SandboxProfile
from nemo_evals.cli import EvaluatorPluginCLI
from nemo_evals.sandbox_profiles_cli import RUNS_OFF, network_cell, table_rows
from nemo_helix_plugin.client.client import NemoClient
from typer.testing import CliRunner

BASE_URL = "http://nhx.test"
API_HOST = "api.nemo.svc.cluster.local"
STANDARD: dict[str, object] = {
    "name": "harbor-standard",
    "is_default": True,
    "egress_allow": [API_HOST],
    "agent_channel": [API_HOST],
    "egress_verification": "strict",
    "max_cpus": 8,
    "max_memory_mb": 32768,
    "max_storage_mb": 102400,
}
WEB: dict[str, object] = {
    "name": "harbor-web",
    "is_default": False,
    "egress_allow": [API_HOST, "*.wikipedia.org"],
    "agent_channel": [API_HOST],
    "egress_verification": "strict",
    "max_cpus": None,
    "max_memory_mb": None,
    "max_storage_mb": None,
}

ClientT = TypeVar("ClientT", bound=NemoClient)


@dataclass
class _Api:
    profiles: list[dict[str, object]] = field(default_factory=lambda: [STANDARD, WEB])
    status: int = 200
    requests: list[httpx.Request] = field(default_factory=list)

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if self.status != 200:
            return httpx.Response(self.status, json={"detail": "Forbidden"})
        return httpx.Response(200, json={"data": self.profiles})


@dataclass
class _State:
    """The slice of the ``nemo`` CLI state (``CLIState``) the command uses."""

    api: _Api
    output_format: str = "json"
    no_truncate: bool = False

    def typed_client(self, client_cls: type[ClientT], timeout: float = 60.0) -> ClientT:
        http_client = httpx.Client(transport=httpx.MockTransport(self.api))
        return client_cls.from_client(NemoClient(base_url=BASE_URL, http_client=http_client))

    def get_workspace(self) -> str | None:
        return "team-a"

    def get_base_url(self, default: str | None = None) -> str | None:
        return BASE_URL

    def get_output_format(self, override: str | None = None, *, apply_non_tty_default: bool = True) -> str:
        return override or self.output_format

    def get_no_truncate(self, override: bool | None = None) -> bool:
        return self.no_truncate if override is None else override

    def get_timestamp_format(self, override: str | None = None) -> str:
        return "iso8601"


@pytest.fixture
def api() -> _Api:
    return _Api()


@pytest.fixture
def app() -> typer.Typer:
    return EvaluatorPluginCLI().get_cli()


def _invoke(app: typer.Typer, api: _Api, *args: str, output_format: str = "json", no_truncate: bool = False) -> Result:
    state = _State(api, output_format, no_truncate)
    return CliRunner().invoke(app, ["sandbox-profiles", "list", *args], obj=state)


def _path(workspace: str) -> str:
    return f"/apis/evals/v2/workspaces/{workspace}/agent-evaluate/sandbox-profiles"


def _cells(row: str) -> list[str]:
    """The cells of one printed row: a Rich table row, a markdown row or a CSV line with no quoted cell."""
    for border in ("│", "|"):
        if border in row:
            return [cell.strip() for cell in row.strip().strip(border).split(border)]
    return row.split(",")


def _profile(**overrides: object) -> SandboxProfile:
    return SandboxProfile.model_validate(WEB | overrides)


# --- Workspace ----------------------------------------------------------------------------------------------


def test_list_reads_the_context_workspace(app: typer.Typer, api: _Api) -> None:
    result = _invoke(app, api)
    assert result.exit_code == 0, result.output
    (request,) = api.requests
    assert (request.method, request.url.path) == ("GET", _path("team-a"))


@pytest.mark.parametrize("flag", ["--workspace", "-w"])
def test_list_forwards_the_workspace_flag(app: typer.Typer, api: _Api, flag: str) -> None:
    result = _invoke(app, api, flag, "research")
    assert result.exit_code == 0, result.output
    assert [request.url.path for request in api.requests] == [_path("research")]


# --- Structured output --------------------------------------------------------------------------------------


@pytest.mark.parametrize("output_format", ["json", "raw"])
def test_json_output_is_the_api_profiles(app: typer.Typer, api: _Api, output_format: str) -> None:
    """Every public field as the API returned it: hostnames spelled out and unset ceilings null."""
    result = _invoke(app, api, "--output-format", output_format)
    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout) == [STANDARD, WEB]


def test_yaml_output_is_the_api_profiles(app: typer.Typer, api: _Api) -> None:
    result = _invoke(app, api, "-f", "yaml")
    assert result.exit_code == 0, result.output
    assert yaml.safe_load(result.stdout) == [STANDARD, WEB]


def test_the_format_falls_back_to_the_context_preference(app: typer.Typer, api: _Api) -> None:
    result = _invoke(app, api, output_format="yaml")
    assert yaml.safe_load(result.stdout) == [STANDARD, WEB]


def test_code_is_not_an_output_format_choice(app: typer.Typer, api: _Api) -> None:
    """The flag doesn't offer ``code``, and a ``code`` context preference is refused before any request."""
    help_text = _invoke(app, api, "--help").stdout
    assert "json" in help_text
    assert "code" not in help_text
    for result in (_invoke(app, api, "-f", "code"), _invoke(app, api, output_format="code")):
        assert result.exit_code == 2
    assert not api.requests


# --- Table --------------------------------------------------------------------------------------------------


def test_table_rows_show_default_network_and_ceilings() -> None:
    rows = table_rows([SandboxProfile.model_validate(STANDARD), SandboxProfile.model_validate(WEB)])
    assert rows == [
        {
            "name": "harbor-standard",
            "default": "yes",
            "egress_check": "strict",
            "network": API_HOST,
            "max_cpus": "8",
            "max_memory": "32768 MB",
            "max_storage": "102400 MB",
        },
        {
            "name": "harbor-web",
            "default": "no",
            "egress_check": "strict",
            "network": f"{API_HOST}, *.wikipedia.org",
            "max_cpus": "-",
            "max_memory": "-",
            "max_storage": "-",
        },
    ]


@pytest.mark.parametrize(
    "egress_allow,agent_channel,expected",
    [
        ([API_HOST], [API_HOST], API_HOST),
        ([API_HOST, "*.wikipedia.org", "10.0.0.0/8"], [API_HOST], f"{API_HOST}, *.wikipedia.org, 10.0.0.0/8"),
        # Every host is named, whether or not the agent channel has it too.
        (["gateway.svc", "metrics.svc"], ["gateway.svc", "metrics.svc"], "gateway.svc, metrics.svc"),
        # The column is the public-task rule only: the agent channel isn't part of it.
        ([], [API_HOST], "none"),
    ],
)
def test_network_cell(egress_allow: list[str], agent_channel: list[str], expected: str) -> None:
    assert network_cell(_profile(egress_allow=egress_allow, agent_channel=agent_channel)) == expected


def test_table_output_has_the_columns_and_one_row_per_profile(app: typer.Typer, api: _Api) -> None:
    result = _invoke(app, api, "--no-truncate", output_format="table")
    assert result.exit_code == 0, result.output
    for header in ("NAME", "DEFAULT", "EGRESS CHECK", "NETWORK", "MAX CPUS", "MAX MEMORY", "MAX STORAGE"):
        assert header in result.stdout
    lines = result.stdout.splitlines()
    standard = next(line for line in lines if "harbor-standard" in line)
    web = next(line for line in lines if "harbor-web" in line)
    for cell in ("yes", "strict", API_HOST, "8", "32768 MB", "102400 MB"):
        assert cell in standard
    assert _cells(web) == ["harbor-web", "no", "strict", f"{API_HOST}, *.wikipedia.org", "-", "-", "-"]


def test_the_table_inherits_no_truncate_from_the_context(app: typer.Typer) -> None:
    """A global `nemo --no-truncate` shows every host, the same as the command's own flag."""
    api = _Api(profiles=[STANDARD | {"egress_allow": LONG_HOSTS}])
    clipped = _invoke(app, api, output_format="table")
    inherited = _invoke(app, api, output_format="table", no_truncate=True)
    assert "*.wikipedia.org" not in clipped.stdout
    assert "*.wikipedia.org" in inherited.stdout
    assert inherited.stdout == _invoke(app, api, "--no-truncate", output_format="table").stdout


@pytest.mark.parametrize("flags", [(), ("--no-truncate",)])
@pytest.mark.parametrize("output_format", ["table", "csv", "markdown"])
def test_a_profile_that_is_not_the_default_says_no(
    app: typer.Typer, output_format: str, flags: tuple[str, ...]
) -> None:
    """Every table format prints the same DEFAULT cell, with and without --no-truncate."""
    result = _invoke(app, _Api(profiles=[WEB | {"egress_allow": ["api.svc"]}]), *flags, output_format=output_format)
    assert result.exit_code == 0, result.output
    row = next(line for line in result.stdout.splitlines() if "harbor-web" in line)
    assert _cells(row) == ["harbor-web", "no", "strict", "api.svc", "-", "-", "-"]


LONG_HOSTS = ["nemo-helix-api.nemo-helix.svc.cluster.local", "*.wikipedia.org"]


@pytest.mark.parametrize("output_format", ["table", "csv", "markdown"])
@pytest.mark.parametrize("mode", ["strict", "default_action", "off"])
def test_the_default_rendering_shows_the_egress_check_however_long_the_hosts(
    app: typer.Typer, output_format: str, mode: str
) -> None:
    """Without --no-truncate the hosts are clipped; the verification mode is a column of its own and isn't."""
    api = _Api(profiles=[STANDARD | {"egress_allow": LONG_HOSTS, "egress_verification": mode}])
    result = _invoke(app, api, output_format=output_format)
    assert result.exit_code == 0, result.output
    row = next(line for line in result.stdout.splitlines() if "harbor-standard" in line)
    assert "*.wikipedia.org" not in row  # the precondition: this rendering clips the hosts
    assert mode in row


def test_csv_output_uses_the_table_columns(app: typer.Typer, api: _Api) -> None:
    result = _invoke(app, api, "-f", "csv")
    assert result.exit_code == 0, result.output
    header, standard, web = result.stdout.strip().splitlines()
    assert header == "NAME,DEFAULT,EGRESS CHECK,NETWORK,MAX CPUS,MAX MEMORY,MAX STORAGE"
    assert standard == f"harbor-standard,yes,strict,{API_HOST},8,32768 MB,102400 MB"
    assert web == f'harbor-web,no,strict,"{API_HOST}, *.wikipedia.org",-,-,-'


# --- Taskset runs off, and errors ---------------------------------------------------------------------------


@pytest.mark.parametrize("output_format", ["table", "csv", "markdown"])
def test_table_formats_say_taskset_runs_are_off_when_there_are_no_profiles(
    app: typer.Typer, output_format: str
) -> None:
    result = _invoke(app, _Api(profiles=[]), output_format=output_format)
    assert result.exit_code == 0, result.output
    assert RUNS_OFF in result.stderr
    assert result.stdout == ""


def test_json_is_an_empty_list_when_there_are_no_profiles(app: typer.Typer) -> None:
    result = _invoke(app, _Api(profiles=[]))
    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout) == []


def test_an_api_error_exits_3(app: typer.Typer) -> None:
    result = _invoke(app, _Api(status=403))
    assert result.exit_code == 3
