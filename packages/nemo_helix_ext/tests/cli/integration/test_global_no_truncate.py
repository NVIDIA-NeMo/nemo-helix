# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""The global ``nemo --no-truncate`` reaches the commands it is documented to affect.

These run the real root app against a real config file, because the bug they
cover sat between the root callback (which stored the option) and the CLI state
(which never read it).
"""

from collections.abc import Callable
from pathlib import Path
from unittest.mock import patch

import httpx
import nemo_helix_ext.client.bootstrap as client_bootstrap
import pytest
import yaml
from click.testing import Result
from nemo_helix_ext.cli.app import app
from typer.testing import CliRunner

LONG_TEXT = "x" * 200
TIMESTAMP = "2026-01-01T00:00:00Z"

_ONE_PAGE = {"page": 1, "page_size": 20, "current_page_size": 1, "total_pages": 1, "total_results": 1}

runner = CliRunner()


def _write_config(path: Path, *, truncate: bool = True) -> None:
    path.write_text(
        yaml.safe_dump(
            {
                "current_context": "active",
                "clusters": [{"name": "active", "base_url": "http://active-host.test"}],
                "users": [{"name": "me", "type": "no-auth"}],
                "contexts": [
                    {"name": "active", "cluster": "active", "user": "me", "preferences": {"truncate": truncate}},
                ],
            }
        )
    )


@pytest.fixture
def config_file(isolated_config, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A real config file; depends on ``isolated_config`` so it runs after ``NHX_*`` is cleared."""
    del isolated_config
    path = tmp_path / "nemo-config.yaml"
    _write_config(path)
    monkeypatch.setenv("NHX_CONFIG_FILE", str(path))
    return path


def _invoke(handler: Callable[[httpx.Request], httpx.Response], *args: str) -> Result:
    real_client = httpx.Client

    def _factory(*client_args, **kwargs):
        kwargs["transport"] = httpx.MockTransport(handler)
        return real_client(*client_args, **kwargs)

    with patch.object(client_bootstrap, "Client", _factory):
        return runner.invoke(app, list(args))


def _workspaces(_request: httpx.Request) -> httpx.Response:
    workspace = {
        "id": "ws-1",
        "name": "ws",
        "description": LONG_TEXT,
        "created_at": TIMESTAMP,
        "updated_at": TIMESTAMP,
    }
    return httpx.Response(200, json={"data": [workspace], "pagination": _ONE_PAGE})


def _files(_request: httpx.Request) -> httpx.Response:
    return httpx.Response(
        200, json={"data": [{"path": LONG_TEXT, "size": 1, "file_ref": LONG_TEXT, "file_url": "http://files.test/f"}]}
    )


def _lists_in_full(result: Result) -> bool:
    assert result.exit_code == 0, result.output
    assert "xxx" in result.output
    return LONG_TEXT in result.output


@pytest.mark.usefixtures("config_file")
@pytest.mark.parametrize(
    ("handler", "command"),
    [
        pytest.param(_workspaces, ("workspaces", "list"), id="workspaces"),
        pytest.param(_files, ("files", "list", "my-fileset"), id="files"),
    ],
)
def test_global_no_truncate_matches_the_command_flag(
    handler: Callable[[httpx.Request], httpx.Response], command: tuple[str, ...]
) -> None:
    assert not _lists_in_full(_invoke(handler, *command, "-f", "csv"))
    assert _lists_in_full(_invoke(handler, *command, "-f", "csv", "--no-truncate"))
    assert _lists_in_full(_invoke(handler, "--no-truncate", *command, "-f", "csv"))


def test_truncate_preference_and_environment_apply(config_file: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _write_config(config_file, truncate=False)
    assert _lists_in_full(_invoke(_workspaces, "workspaces", "list", "-f", "csv"))

    monkeypatch.setenv("NHX_TRUNCATE", "true")
    assert not _lists_in_full(_invoke(_workspaces, "workspaces", "list", "-f", "csv"))
    assert _lists_in_full(_invoke(_workspaces, "--no-truncate", "workspaces", "list", "-f", "csv"))
