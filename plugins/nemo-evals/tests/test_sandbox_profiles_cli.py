# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""``nemo evals runs sandbox-profiles list``, driven over a recording ``httpx.MockTransport``.

The command runs against a stand-in ``nemo`` CLI state, so each test pins the request it sent and what it
printed.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field

import httpx
import pytest
import typer
import yaml
from click.testing import Result
from nemo_evals.api.sandbox_profile_schemas import HarborSandboxProfile, SandboxNetworkPreview, TaskSandboxNetwork
from nemo_evals.runs_cli import add_runs_commands
from nemo_evals.sandbox_profiles_cli import (
    RUNS_OFF,
    access_cell,
    gpus_cell,
    network_cell,
    network_notes,
    network_rows,
    table_rows,
)
from nemo_helix_plugin.client.client import NemoClient
from typer.testing import CliRunner

BASE_URL = "http://nhx.test"
API_HOST = "api.nemo.svc.cluster.local"
STANDARD: dict[str, object] = {
    "name": "harbor-standard",
    "is_default": True,
    "restricted": False,
    "can_use": True,
    "backend": None,
    "platform_egress": False,
    "egress_allow": [API_HOST],
    "agent_channel": [API_HOST],
    "agent_setup_egress": ["pypi.org"],
    "egress_verification": "strict",
    "max_cpus": 8,
    "max_memory_mb": 32768,
    "max_storage_mb": 102400,
    "max_gpus": 2,
    "gpu_types": ["A100"],
    "max_sandbox_lifetime_s": 3600,
}
WEB: dict[str, object] = {
    "name": "harbor-web",
    "is_default": False,
    "restricted": False,
    "can_use": True,
    "backend": None,
    "platform_egress": False,
    "egress_allow": [API_HOST, "*.wikipedia.org"],
    "agent_channel": [API_HOST],
    "agent_setup_egress": [],
    "egress_verification": "strict",
    "max_cpus": None,
    "max_memory_mb": None,
    "max_storage_mb": None,
    "max_gpus": 0,
    "gpu_types": [],
    "max_sandbox_lifetime_s": 30600,
}


def _sandbox(
    mode: str,
    allowed: list[str],
    uncovered: list[str] | None = None,
    *,
    sandbox: str = "agent",
    steps: tuple[str, ...] = (),
) -> dict[str, object]:
    return {
        "sandbox": sandbox,
        "steps": list(steps),
        "network_mode": mode,
        "allowed_hosts": allowed,
        "uncovered_hosts": uncovered or [],
    }


def _uncovered(hosts: str, role: str = "agent") -> dict[str, object]:
    detail = f"the {role} sandbox asks for hosts the profile doesn't cover: {hosts}"
    return {"reason": "uncovered_hosts", "step": None, "role": role, "detail": detail}


def _change(role: str, detail: str, step: str | None = None) -> dict[str, object]:
    return {"reason": "unsupported_network_change", "step": step, "role": role, "detail": detail}


def _task(
    name: str, index: int, *sandboxes: dict[str, object], refusals: tuple[dict[str, object], ...] = ()
) -> dict[str, object]:
    return {
        "task": f"default/{name}",
        "task_index": index,
        "refused": bool(refusals),
        "refusals": list(refusals),
        "sandboxes": list(sandboxes),
    }


PUBLIC_HOSTS = [API_HOST, "*.wikipedia.org"]
QUIET_AGENT = "the agent phase asks for network no-network, but the agent sandbox it runs in starts with public"
PREVIEW: dict[str, object] = {
    "profile": "harbor-web",
    "taskset": "default/suite#" + "0" * 64,
    "egress_verification": "strict",
    "enforced": True,
    "agent_setup_hosts": ["pypi.org"],
    "tasks": [
        _task("open-1", 0, _sandbox("public", PUBLIC_HOSTS)),
        _task("open-2", 1, _sandbox("public", PUBLIC_HOSTS)),
        _task("offline", 2, _sandbox("no-network", [API_HOST])),
        _task(
            "pypi", 3, _sandbox("allowlist", ["pypi.org", API_HOST], ["pypi.org"]), refusals=(_uncovered("pypi.org"),)
        ),
        # The same sandbox as the open tasks, but its agent phase asks for a network change.
        _task("quiet-agent", 4, _sandbox("public", PUBLIC_HOSTS), refusals=(_change("agent", QUIET_AGENT),)),
        _task(
            "checked",
            5,
            _sandbox("public", PUBLIC_HOSTS),
            _sandbox("no-network", [API_HOST], sandbox="verifier", steps=("build", "solve")),
        ),
    ],
}


@dataclass
class _Api:
    profiles: list[dict[str, object]] = field(default_factory=lambda: [STANDARD, WEB])
    status: int = 200
    preview: dict[str, object] = field(default_factory=lambda: PREVIEW)
    requests: list[httpx.Request] = field(default_factory=list)

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if self.status != 200:
            return httpx.Response(self.status, json={"detail": "Forbidden"})
        if request.url.path.endswith("/network"):
            return httpx.Response(200, json=self.preview)
        return httpx.Response(200, json={"data": self.profiles})


@dataclass
class _State:
    """The slice of the ``nemo`` CLI state (``CLIState``) the command uses; the client is injected."""

    api: _Api
    output_format: str = "json"
    no_truncate: bool = False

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


def _invoke(
    api: _Api, *args: str, output_format: str = "json", no_truncate: bool = False, command: str = "list"
) -> Result:
    """Run ``runs sandbox-profiles list`` with a client over ``api``, injected the way the runs commands take it."""
    app = typer.Typer()
    with httpx.Client(transport=httpx.MockTransport(api)) as http_client:
        client = NemoClient(base_url=BASE_URL, http_client=http_client)
        add_runs_commands(app, lambda: client)
        state = _State(api, output_format, no_truncate)
        return CliRunner().invoke(app, ["runs", "sandbox-profiles", command, *args], obj=state)


def _path(workspace: str) -> str:
    return f"/apis/evals/v2/workspaces/{workspace}/agent-evaluate/sandbox-profiles"


def _cells(row: str) -> list[str]:
    """The cells of one printed row: a Rich table row, a markdown row or a CSV line with no quoted cell."""
    for border in ("│", "|"):
        if border in row:
            return [cell.strip() for cell in row.strip().strip(border).split(border)]
    return row.split(",")


def _profile(**overrides: object) -> HarborSandboxProfile:
    return HarborSandboxProfile.model_validate(WEB | overrides)


# --- Workspace ----------------------------------------------------------------------------------------------


def test_list_reads_the_context_workspace(api: _Api) -> None:
    result = _invoke(api)
    assert result.exit_code == 0, result.output
    (request,) = api.requests
    assert (request.method, request.url.path) == ("GET", _path("team-a"))


@pytest.mark.parametrize("flag", ["--workspace", "-w"])
def test_list_forwards_the_workspace_flag(api: _Api, flag: str) -> None:
    result = _invoke(api, flag, "research")
    assert result.exit_code == 0, result.output
    assert [request.url.path for request in api.requests] == [_path("research")]


# --- Structured output --------------------------------------------------------------------------------------


@pytest.mark.parametrize("output_format", ["json", "raw"])
def test_json_output_is_the_api_profiles(api: _Api, output_format: str) -> None:
    """Every public field as the API returned it: hostnames spelled out and unset ceilings null."""
    result = _invoke(api, "--output-format", output_format)
    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout) == [STANDARD, WEB]


def test_yaml_output_is_the_api_profiles(api: _Api) -> None:
    result = _invoke(api, "-f", "yaml")
    assert result.exit_code == 0, result.output
    assert yaml.safe_load(result.stdout) == [STANDARD, WEB]


def test_the_format_falls_back_to_the_context_preference(api: _Api) -> None:
    result = _invoke(api, output_format="yaml")
    assert yaml.safe_load(result.stdout) == [STANDARD, WEB]


def test_code_is_not_an_output_format_choice(api: _Api) -> None:
    """The flag doesn't offer ``code``, and a ``code`` context preference is refused before any request."""
    help_text = _invoke(api, "--help").stdout
    assert "json" in help_text
    assert "code" not in help_text
    for result in (_invoke(api, "-f", "code"), _invoke(api, output_format="code")):
        assert result.exit_code == 2
    assert not api.requests


# --- Table --------------------------------------------------------------------------------------------------


def test_table_rows_show_default_network_and_ceilings() -> None:
    rows = table_rows([HarborSandboxProfile.model_validate(STANDARD), HarborSandboxProfile.model_validate(WEB)])
    assert rows == [
        {
            "name": "harbor-standard",
            "default": "yes",
            "access": "open",
            "runs_on": "opensandbox",
            "egress_check": "strict",
            "network": API_HOST,
            "max_cpus": "8",
            "max_memory": "32768 MB",
            "max_storage": "102400 MB",
            "max_gpus": "2 (A100)",
        },
        {
            "name": "harbor-web",
            "default": "no",
            "access": "open",
            "runs_on": "opensandbox",
            "egress_check": "strict",
            "network": f"{API_HOST}, *.wikipedia.org",
            "max_cpus": "-",
            "max_memory": "-",
            "max_storage": "-",
            "max_gpus": "0",
        },
    ]


@pytest.mark.parametrize(
    "restricted,can_use,expected",
    [
        (False, True, "open"),
        (True, True, "restricted (granted)"),
        (True, False, "restricted (no access)"),
    ],
)
def test_access_cell(restricted: bool, can_use: bool, expected: str) -> None:
    assert access_cell(_profile(restricted=restricted, can_use=can_use)) == expected


def test_the_table_shows_a_restricted_profile_the_caller_cannot_use() -> None:
    api = _Api(profiles=[STANDARD, WEB | {"restricted": True, "can_use": False}])
    result = _invoke(api, "--no-truncate", output_format="table")
    assert result.exit_code == 0, result.output
    web = next(line for line in result.stdout.splitlines() if "harbor-web" in line)
    assert _cells(web)[:3] == ["harbor-web", "no", "restricted (no access)"]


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


@pytest.mark.parametrize(
    "max_gpus,gpu_types,expected",
    [(0, [], "0"), (0, ["A100"], "0"), (4, [], "4"), (2, ["A100", "H100"], "2 (A100, H100)")],
)
def test_gpus_cell(max_gpus: int, gpu_types: list[str], expected: str) -> None:
    assert gpus_cell(_profile(max_gpus=max_gpus, gpu_types=gpu_types)) == expected


def test_table_output_has_the_columns_and_one_row_per_profile(api: _Api) -> None:
    result = _invoke(api, "--no-truncate", output_format="table")
    assert result.exit_code == 0, result.output
    for header in (
        "NAME",
        "DEFAULT",
        "ACCESS",
        "RUNS ON",
        "EGRESS CHECK",
        "NETWORK",
        "MAX CPUS",
        "MAX MEMORY",
        "MAX STORAGE",
        "MAX GPUS",
    ):
        assert header in result.stdout
    lines = result.stdout.splitlines()
    standard = next(line for line in lines if "harbor-standard" in line)
    web = next(line for line in lines if "harbor-web" in line)
    for cell in ("yes", "strict", API_HOST, "8", "32768 MB", "102400 MB", "2 (A100)"):
        assert cell in standard
    assert _cells(web) == [
        "harbor-web",
        "no",
        "open",
        "opensandbox",
        "strict",
        f"{API_HOST}, *.wikipedia.org",
        "-",
        "-",
        "-",
        "0",
    ]


def test_a_backend_profile_runs_on_its_backend_with_no_egress_check() -> None:
    """The table shows a backend profile's backend under RUNS ON and - under EGRESS CHECK."""
    on_backend = HarborSandboxProfile.model_validate(WEB | {"backend": "test-backend", "egress_verification": None})
    (row,) = table_rows([on_backend])
    assert (row["runs_on"], row["egress_check"]) == ("test-backend", "-")


def test_a_platform_egress_profile_shows_platform_rules() -> None:
    """The NETWORK cell says platform rules when the profile's sandboxes use their platform's rules."""
    profile = HarborSandboxProfile.model_validate(
        WEB | {"backend": "test-backend", "platform_egress": True, "egress_allow": [], "egress_verification": None}
    )
    assert network_cell(profile) == "platform rules"


def test_the_table_inherits_no_truncate_from_the_context() -> None:
    """A global `nemo --no-truncate` shows every host, the same as the command's own flag."""
    api = _Api(profiles=[STANDARD | {"egress_allow": LONG_HOSTS}])
    clipped = _invoke(api, output_format="table")
    inherited = _invoke(api, output_format="table", no_truncate=True)
    assert "*.wikipedia.org" not in clipped.stdout
    assert "*.wikipedia.org" in inherited.stdout
    assert inherited.stdout == _invoke(api, "--no-truncate", output_format="table").stdout


@pytest.mark.parametrize("flags", [(), ("--no-truncate",)])
@pytest.mark.parametrize("output_format", ["table", "csv", "markdown"])
def test_a_profile_that_is_not_the_default_says_no(output_format: str, flags: tuple[str, ...]) -> None:
    """Every table format prints the same DEFAULT cell, with and without --no-truncate."""
    result = _invoke(_Api(profiles=[WEB | {"egress_allow": ["api.svc"]}]), *flags, output_format=output_format)
    assert result.exit_code == 0, result.output
    row = next(line for line in result.stdout.splitlines() if "harbor-web" in line)
    assert _cells(row) == ["harbor-web", "no", "open", "opensandbox", "strict", "api.svc", "-", "-", "-", "0"]


LONG_HOSTS = ["nemo-helix-api.nemo-helix.svc.cluster.local", "*.wikipedia.org"]


@pytest.mark.parametrize("output_format", ["table", "csv", "markdown"])
@pytest.mark.parametrize("mode", ["strict", "default_action", "off"])
def test_the_default_rendering_shows_the_egress_check_however_long_the_hosts(output_format: str, mode: str) -> None:
    """Without --no-truncate the hosts are clipped; the verification mode is a column of its own and isn't."""
    api = _Api(profiles=[STANDARD | {"egress_allow": LONG_HOSTS, "egress_verification": mode}])
    result = _invoke(api, output_format=output_format)
    assert result.exit_code == 0, result.output
    row = next(line for line in result.stdout.splitlines() if "harbor-standard" in line)
    assert "*.wikipedia.org" not in row  # the precondition: this rendering clips the hosts
    assert mode in row


def test_csv_output_uses_the_table_columns(api: _Api) -> None:
    result = _invoke(api, "-f", "csv")
    assert result.exit_code == 0, result.output
    header, standard, web = result.stdout.strip().splitlines()
    assert header == "NAME,DEFAULT,ACCESS,RUNS ON,EGRESS CHECK,NETWORK,MAX CPUS,MAX MEMORY,MAX STORAGE,MAX GPUS"
    assert standard == f"harbor-standard,yes,open,opensandbox,strict,{API_HOST},8,32768 MB,102400 MB,2 (A100)"
    assert web == f'harbor-web,no,open,opensandbox,strict,"{API_HOST}, *.wikipedia.org",-,-,-,0'


# --- Taskset runs off, and errors ---------------------------------------------------------------------------


@pytest.mark.parametrize("output_format", ["table", "csv", "markdown"])
def test_table_formats_say_taskset_runs_are_off_when_there_are_no_profiles(output_format: str) -> None:
    result = _invoke(_Api(profiles=[]), output_format=output_format)
    assert result.exit_code == 0, result.output
    assert RUNS_OFF in result.stderr
    assert result.stdout == ""


def test_json_is_an_empty_list_when_there_are_no_profiles() -> None:
    result = _invoke(_Api(profiles=[]))
    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout) == []


def test_an_api_error_exits_3() -> None:
    result = _invoke(_Api(status=403))
    assert result.exit_code == 3


# --- network ------------------------------------------------------------------------------------------------


def _preview(**overrides: object) -> SandboxNetworkPreview:
    return SandboxNetworkPreview.model_validate(PREVIEW | overrides)


def _row(tasks: str, task: str, sandbox: str, mode: str, allowed: str, uncovered: str = "-", refused: str = "-"):
    return {
        "tasks": tasks,
        "task": task,
        "sandbox": sandbox,
        "mode": mode,
        "allowed": allowed,
        "uncovered": uncovered,
        "refused": refused,
    }


def test_network_rows_group_tasks_that_get_the_same_network() -> None:
    public = f"{API_HOST}, *.wikipedia.org"
    assert network_rows(_preview().tasks) == [
        _row("2", "default/open-1 (+1 more)", "agent", "public", public),
        _row("1", "default/offline", "agent", "no-network", API_HOST),
        _row("1", "default/pypi", "agent", "allowlist", f"pypi.org, {API_HOST}", "pypi.org", "hosts not covered"),
        # Not merged with the open tasks, whose sandbox is the same: it would be refused.
        _row("1", "default/quiet-agent", "agent", "public", public, refused="network change"),
        # One row per sandbox, the verifier's naming every step that shares its network.
        _row("1", "default/checked", "agent", "public", public),
        _row("1", "default/checked", "verifier (build, solve)", "no-network", API_HOST),
    ]


def test_a_sandbox_that_reaches_nothing_says_none() -> None:
    task = TaskSandboxNetwork.model_validate(_task("closed", 0, _sandbox("no-network", [])))
    assert [row["allowed"] for row in network_rows([task])] == ["none"]


def test_a_task_refused_for_both_reasons_shows_both() -> None:
    task = TaskSandboxNetwork.model_validate(
        _task(
            "both",
            0,
            _sandbox("allowlist", ["pypi.org", API_HOST], ["pypi.org"]),
            refusals=(_uncovered("pypi.org"), _change("verifier", "the verifier phase asks for network public")),
        )
    )
    assert [row["refused"] for row in network_rows([task])] == ["hosts not covered, network change"]


def test_network_notes_name_the_setup_hosts_and_the_refused_tasks() -> None:
    preview = _preview()
    notes = network_notes(preview, preview.tasks)
    assert notes[0] == f"Profile harbor-web, taskset {PREVIEW['taskset']}, egress check strict."
    assert (
        "Also open only while the agent installs itself (not on an agent layer, or for an agent that installs nothing): pypi.org"
        in notes
    )
    assert any(note.startswith("1 task(s) ask for hosts") and "default/pypi" in note for note in notes)
    assert not any("unenforced" in note or "default_action" in note for note in notes)


def test_network_notes_give_the_reason_for_each_unsupported_network_change() -> None:
    preview = _preview()
    notes = network_notes(preview, preview.tasks)
    start = next(index for index, note in enumerate(notes) if note.startswith("1 task(s) ask a sandbox to change"))
    assert notes[start + 1] == f"  default/quiet-agent: {QUIET_AGENT}"


def test_network_notes_list_every_reason_of_a_task_with_a_network_change() -> None:
    """Hosts an override asks for aren't in NOT COVERED, so the notes are where they show."""
    hosts: dict[str, object] = {
        "reason": "uncovered_hosts",
        "step": "solve",
        "role": "agent",
        "detail": "step solve: the agent phase asks for hosts the profile doesn't cover: pypi.org",
    }
    change = _change("agent", "step solve: the agent phase asks for network allowlist (pypi.org)", step="solve")
    task = _task("override", 0, _sandbox("public", PUBLIC_HOSTS), refusals=(hosts, change))
    preview = _preview(tasks=[task])

    notes = network_notes(preview, preview.tasks)

    assert f"  default/override: {hosts['detail']}" in notes
    assert f"  default/override: {change['detail']}" in notes
    assert [row["refused"] for row in network_rows(preview.tasks)] == ["hosts not covered, network change"]


def test_network_notes_warn_when_the_egress_check_is_off() -> None:
    preview = _preview(egress_verification="off", enforced=False, agent_setup_hosts=[])
    notes = network_notes(preview, preview.tasks)
    assert any("unenforced" in note for note in notes)
    assert not any("installs itself" in note for note in notes)


def test_network_notes_say_default_action_does_not_verify_the_hosts_are_complete() -> None:
    preview = _preview(egress_verification="default_action")
    notes = network_notes(preview, preview.tasks)
    assert any("default_action" in note and "only logged" in note for note in notes)
    assert not any("unenforced" in note for note in notes)


def test_network_requests_the_profile_and_taskset(api: _Api) -> None:
    result = _invoke(api, "harbor-web", "--taskset", "default/suite", "--workspace", "team-a", command="network")
    assert result.exit_code == 0, result.output
    (request,) = api.requests
    assert request.url.path == "/apis/evals/v2/workspaces/team-a/agent-evaluate/sandbox-profiles/harbor-web/network"
    assert request.url.params["taskset"] == "default/suite"
    assert json.loads(result.stdout) == PREVIEW


def test_network_table_has_the_columns_and_one_row_per_distinct_network(api: _Api) -> None:
    result = _invoke(
        api, "harbor-web", "--taskset", "default/suite", "--no-truncate", output_format="table", command="network"
    )
    assert result.exit_code == 0, result.output
    for header in ("TASKS", "TASK", "SANDBOX", "MODE", "ALLOWED HOSTS", "NOT COVERED", "REFUSED"):
        assert header in result.stdout
    assert "default/open-1 (+1 more)" in result.stdout
    assert "default/open-2" not in result.stdout


def test_network_task_filters_to_one_task_by_name(api: _Api) -> None:
    result = _invoke(api, "harbor-web", "--taskset", "default/suite", "--task", "pypi", command="network")
    assert result.exit_code == 0, result.output
    assert [task["task"] for task in json.loads(result.stdout)["tasks"]] == ["default/pypi"]


def test_network_task_that_is_not_in_the_taskset_is_a_usage_error(api: _Api) -> None:
    result = _invoke(api, "harbor-web", "--taskset", "default/suite", "--task", "absent", command="network")
    assert result.exit_code != 0
    assert "has no task 'absent'" in result.output
