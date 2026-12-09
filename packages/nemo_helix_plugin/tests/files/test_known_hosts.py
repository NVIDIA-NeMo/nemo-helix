# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

import base64
import hashlib
import hmac

import pytest
from nemo_helix_plugin.files.known_hosts import (
    KnownHostEntries,
    LocalVerdict,
    check_against_known_hosts,
    key_with_fingerprint,
    known_host_entries,
    known_hosts_name,
    normalize_fingerprint,
)
from nemo_helix_plugin.files.storage_config import parse_ssh_remote
from nemo_helix_plugin.files.types import SshHostKey

HOST = "gitlab.example.com"
HOST_ON_PORT = f"[{HOST}]:2222"
ED25519 = ("ssh-ed25519", "AAAAC3NzaC1lZDI1NTE5AAAAIEd25519KeyBlob")
RSA = ("ssh-rsa", "AAAAB3NzaC1yc2EAAAADAQABAAABAQRsaKeyBlob")
SCANNED = SshHostKey(key_type=ED25519[0], fingerprint="SHA256:abc", known_hosts_line=f"{HOST} {' '.join(ED25519)}")


def _hashed(name: str, salt: bytes = b"0123456789abcdefghij") -> str:
    digest = hmac.new(salt, name.encode(), hashlib.sha1).digest()
    return f"|1|{base64.b64encode(salt).decode()}|{base64.b64encode(digest).decode()}"


@pytest.mark.parametrize(
    ("url", "name"),
    [(f"git@{HOST}:org/repo.git", HOST), (f"ssh://git@{HOST}:2222/org/repo.git", HOST_ON_PORT)],
)
def test_known_hosts_name_brackets_only_a_non_default_port(url: str, name: str) -> None:
    assert known_hosts_name(parse_ssh_remote(url)) == name


@pytest.mark.parametrize(
    ("patterns", "name", "listed"),
    [
        (f"other.example.com,{HOST}", HOST, True),
        ("GitLab.Example.COM", "gitlab.EXAMPLE.com", True),
        ("*.example.com", HOST, True),
        ("gitlab?.example.com", "gitlab2.example.com", True),
        ("gitlab?.example.com", HOST, False),
        (f"*.example.com,!{HOST}", HOST, False),
        (f"!{HOST},*.example.com", HOST, False),
        (HOST_ON_PORT, HOST_ON_PORT, True),
        (HOST_ON_PORT, HOST, False),
        ("[*.example.com]:2222", HOST_ON_PORT, True),
        ("*" * 24 + "b", HOST, False),
        (_hashed(HOST), HOST, True),
        (_hashed(HOST_ON_PORT), HOST_ON_PORT, True),
        (_hashed(HOST_ON_PORT), HOST, False),
        (_hashed(HOST, salt=b"short"), HOST, False),
    ],
)
def test_known_host_entries_matches_hosts_as_ssh_does(patterns: str, name: str, listed: bool) -> None:
    known_hosts = f"# comment\n\n  {patterns} {' '.join(ED25519)} deploy@build-host"

    assert known_host_entries(known_hosts, name).trusted == ({ED25519} if listed else frozenset())


@pytest.mark.parametrize(("marker", "revoked"), [("@revoked", True), ("@cert-authority", False), ("@REVOKED", False)])
def test_known_host_entries_keeps_only_revoked_marker_lines(marker: str, revoked: bool) -> None:
    entries = known_host_entries(f"{marker} {HOST} {' '.join(ED25519)}", HOST)

    assert entries.trusted == frozenset()
    assert entries.revoked == ({ED25519} if revoked else frozenset())


def test_known_host_entries_collects_every_line_for_the_host() -> None:
    known_hosts = f"{HOST} {' '.join(ED25519)}\n{HOST} {' '.join(RSA)}\n@revoked * {' '.join(RSA)}"

    assert known_host_entries(known_hosts, HOST) == KnownHostEntries(frozenset({ED25519, RSA}), frozenset({RSA}))


@pytest.mark.parametrize(
    ("trusted", "revoked", "verdict"),
    [
        ({ED25519}, set(), LocalVerdict.MATCH),
        ({RSA, ED25519}, set(), LocalVerdict.MATCH),
        ({RSA}, set(), LocalVerdict.MISMATCH),
        ({ED25519}, {ED25519}, LocalVerdict.MISMATCH),
        (set(), set(), LocalVerdict.UNKNOWN),
    ],
)
def test_check_against_known_hosts(
    trusted: set[tuple[str, str]], revoked: set[tuple[str, str]], verdict: LocalVerdict
) -> None:
    check = check_against_known_hosts([SCANNED], KnownHostEntries(frozenset(trusted), frozenset(revoked)))

    assert check.verdict is verdict
    assert check.key == (SCANNED if verdict is LocalVerdict.MATCH else None)


@pytest.mark.parametrize("typed", ["SHA256:abc", "abc=", " SHA256:abc= "])
def test_fingerprints_compare_with_or_without_prefix_and_padding(typed: str) -> None:
    assert key_with_fingerprint([SCANNED], typed) == SCANNED


@pytest.mark.parametrize("typed", ["MD5:aa:bb:cc", "sha256:abc"])
def test_fingerprints_in_another_hash_or_spelling_are_rejected(typed: str) -> None:
    with pytest.raises(ValueError, match="is not a SHA256 fingerprint"):
        normalize_fingerprint(typed)
