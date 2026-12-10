# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

import re
from pathlib import Path

import click
import pytest
from nemo_helix_plugin import cli_git_host_keys
from nemo_helix_plugin.cli_git_host_keys import choose_host_key, key_type_label
from nemo_helix_plugin.files.storage_config import parse_ssh_remote
from nemo_helix_plugin.files.types import SshHostKey

REMOTE = parse_ssh_remote("git@gitlab.example.com:org/repo.git")
OTHER_KEY_LINE = "gitlab.example.com ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIDifferentKey"
ED25519 = SshHostKey(
    key_type="ssh-ed25519",
    fingerprint="SHA256:edfingerprint",
    known_hosts_line="gitlab.example.com ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIEd25519KeyBlob",
)
RSA = SshHostKey(
    key_type="ssh-rsa",
    fingerprint="SHA256:rsafingerprint",
    known_hosts_line="gitlab.example.com ssh-rsa AAAAB3NzaC1yc2EAAAADAQABAAABAQRsaKeyBlob",
)
SCANNED = [ED25519, RSA]


@pytest.fixture(autouse=True)
def piped_without_a_default_known_hosts(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(cli_git_host_keys, "is_stdin_available", lambda: True)
    monkeypatch.setattr(cli_git_host_keys, "DEFAULT_KNOWN_HOSTS_FILE", tmp_path / "missing")


@pytest.fixture
def terminal(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(cli_git_host_keys, "is_stdin_available", lambda: False)
    monkeypatch.setattr(cli_git_host_keys, "confirm", lambda *args, **kwargs: True)


def _known_hosts(tmp_path: Path, *lines: str) -> Path:
    path = tmp_path / "known_hosts"
    path.write_text("".join(f"{line}\n" for line in lines))
    return path


@pytest.mark.parametrize(
    ("key_type", "label"),
    [("ssh-ed25519", "ED25519"), ("ssh-rsa", "RSA"), ("ecdsa-sha2-nistp256", "ECDSA"), ("sk-ssh-x", "sk-ssh-x")],
)
def test_key_type_label(key_type: str, label: str) -> None:
    assert key_type_label(key_type) == label


@pytest.mark.parametrize(
    ("known_hosts", "host_key"),
    [((), "rsafingerprint"), ((OTHER_KEY_LINE,), "SHA256:rsafingerprint"), ((RSA.known_hosts_line,), None)],
)
def test_trusts_the_key_named_by_host_key_or_listed_in_known_hosts(
    tmp_path: Path, known_hosts: tuple[str, ...], host_key: str | None
) -> None:
    known_hosts_file = _known_hosts(tmp_path, *known_hosts)

    assert choose_host_key(SCANNED, REMOTE, host_key=host_key, known_hosts_file=known_hosts_file) == RSA


@pytest.mark.parametrize(
    ("known_hosts", "host_key", "error", "message"),
    [
        ((), "SHA256:other", click.ClickException, "offered no key with fingerprint SHA256:other"),
        ((), "MD5:aa:bb", click.BadParameter, "MD5:aa:bb is not a SHA256 fingerprint"),
        ((), None, click.UsageError, "pass it with --host-key"),
        ((OTHER_KEY_LINE,), None, click.ClickException, "does not match"),
        ((f"@revoked {RSA.known_hosts_line}",), "rsafingerprint", click.ClickException, "is marked @revoked"),
        (
            (f"@revoked {ED25519.known_hosts_line}", f"@revoked {RSA.known_hosts_line}"),
            None,
            click.ClickException,
            "Every key",
        ),
    ],
)
def test_refuses_a_key_it_cannot_trust(
    tmp_path: Path, known_hosts: tuple[str, ...], host_key: str | None, error: type[Exception], message: str
) -> None:
    known_hosts_file = _known_hosts(tmp_path, *known_hosts)

    with pytest.raises(click.ClickException, match=re.escape(message)) as raised:
        choose_host_key(SCANNED, REMOTE, host_key=host_key, known_hosts_file=known_hosts_file)

    assert type(raised.value) is error


def test_a_missing_default_known_hosts_counts_as_empty() -> None:
    assert choose_host_key(SCANNED, REMOTE, host_key="SHA256:rsafingerprint") == RSA


def test_an_explicit_known_hosts_file_that_cannot_be_read_is_a_usage_error(tmp_path: Path) -> None:
    with pytest.raises(click.BadParameter, match="cannot read .*missing: No such file or directory") as raised:
        choose_host_key(SCANNED, REMOTE, host_key="SHA256:rsafingerprint", known_hosts_file=tmp_path / "missing")

    assert raised.value.param_hint == "'--known-hosts-file'"


@pytest.mark.parametrize(("revoked", "offered"), [((), ED25519), ((ED25519,), RSA)])
def test_an_unknown_host_on_a_terminal_confirms_the_first_key_not_revoked(
    terminal: None,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    revoked: tuple[SshHostKey, ...],
    offered: SshHostKey,
) -> None:
    known_hosts_file = _known_hosts(tmp_path, *(f"@revoked {key.known_hosts_line}" for key in revoked))

    assert choose_host_key(SCANNED, REMOTE, host_key=None, known_hosts_file=known_hosts_file) == offered
    assert f"key fingerprint is {offered.fingerprint}" in capsys.readouterr().err


def test_no_scanned_keys_is_an_error() -> None:
    with pytest.raises(click.ClickException, match="returned no SSH host keys"):
        choose_host_key([], REMOTE, host_key=None)
