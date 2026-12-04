# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Decide which SSH host key a git storage trusts: ``--host-key``, then local known_hosts, then a prompt."""

from __future__ import annotations

from pathlib import Path

import click
import typer
from nemo_helix_plugin.cli_input import is_stdin_available
from nemo_helix_plugin.files.client import FilesClient
from nemo_helix_plugin.files.known_hosts import (
    KnownHostEntries,
    LocalVerdict,
    check_against_known_hosts,
    is_revoked,
    key_with_fingerprint,
    known_host_entries,
    known_hosts_name,
    normalize_fingerprint,
)
from nemo_helix_plugin.files.storage_config import GitLookupStorageConfig, SshRemote
from nemo_helix_plugin.files.types import FindGitRepositoryFilesRequest, SshHostKey
from typer import confirm

DEFAULT_KNOWN_HOSTS_FILE = Path("~/.ssh/known_hosts")
HOST_KEY_HELP = (
    "SHA256 fingerprint of the host key to trust, checked against one from a trusted source. "
    "Without it, the key must already be in --known-hosts-file, or you confirm it at a prompt."
)
KNOWN_HOSTS_FILE_HELP = (
    f"Your known_hosts file to recognize the host from, by default {DEFAULT_KNOWN_HOSTS_FILE}; the system-wide "
    "/etc/ssh/ssh_known_hosts is not read. A host listed there under another key is refused."
)

_KEY_TYPE_LABELS = {"ssh-ed25519": "ED25519", "ssh-rsa": "RSA"}


def key_type_label(key_type: str) -> str:
    """The algorithm name ssh prints beside a fingerprint, e.g. ED25519 or ECDSA."""
    if key_type.startswith("ecdsa-"):
        return "ECDSA"
    return _KEY_TYPE_LABELS.get(key_type, key_type)


def _describe(host_key: SshHostKey) -> str:
    return f"{key_type_label(host_key.key_type)} {host_key.fingerprint}"


def _key_list(host_keys: list[SshHostKey]) -> str:
    return "\n".join(f"  {_describe(host_key)}" for host_key in host_keys)


def _wanted_fingerprint(host_key: str) -> str:
    try:
        return normalize_fingerprint(host_key)
    except ValueError as exc:
        raise click.BadParameter(
            f"{exc}. Pass the SHA256 fingerprint as `ssh-keygen -lf` prints it.", param_hint="'--host-key'"
        ) from exc


def _local_entries(remote: SshRemote, known_hosts_file: Path, *, explicit: bool) -> KnownHostEntries:
    try:
        text = known_hosts_file.expanduser().read_text(encoding="utf-8", errors="replace")
    except OSError as exc:
        if explicit:
            raise click.BadParameter(
                f"cannot read {known_hosts_file}: {exc.strerror or exc}", param_hint="'--known-hosts-file'"
            ) from exc
        text = ""
    return known_host_entries(text, known_hosts_name(remote))


def choose_host_key(
    host_keys: list[SshHostKey],
    remote: SshRemote,
    *,
    host_key: str | None,
    known_hosts_file: Path | None = None,
) -> SshHostKey:
    """Pick the scanned key to trust, or raise ``click.ClickException`` / ``click.Abort``.

    Without *known_hosts_file*, ``~/.ssh/known_hosts`` is read and counts as empty when it cannot be.
    """
    authority = remote.authority
    wanted = None if host_key is None else _wanted_fingerprint(host_key)
    known_hosts_path = DEFAULT_KNOWN_HOSTS_FILE if known_hosts_file is None else known_hosts_file
    entries = _local_entries(remote, known_hosts_path, explicit=known_hosts_file is not None)
    if not host_keys:
        raise click.ClickException(f"{authority} returned no SSH host keys.")

    usable = [key for key in host_keys if not is_revoked(key, entries)]

    if wanted is not None:
        chosen = key_with_fingerprint(host_keys, wanted)
        if chosen is None:
            raise click.ClickException(
                f"{authority} offered no key with fingerprint {wanted}. It offered:\n{_key_list(host_keys)}"
            )
        if chosen not in usable:
            raise click.ClickException(f"{_describe(chosen)} is marked @revoked in {known_hosts_path}.")
        return chosen

    if not usable:
        raise click.ClickException(
            f"Every key {authority} offered is marked @revoked in {known_hosts_path}:\n{_key_list(host_keys)}"
        )

    check = check_against_known_hosts(usable, entries)
    if check.verdict is LocalVerdict.MATCH and check.key is not None:
        typer.echo(f"Host key for {authority} matches {known_hosts_path}: {_describe(check.key)}", err=True)
        return check.key
    if check.verdict is LocalVerdict.MISMATCH:
        raise click.ClickException(
            f"The host key of {authority} does not match {known_hosts_path}. The host may have been re-keyed, "
            "or someone may be intercepting the connection. Nothing was read. If you know the host changed "
            f"its key, update {known_hosts_path} or pass --host-key with the new fingerprint. It offered:\n"
            f"{_key_list(host_keys)}"
        )

    if is_stdin_available():
        raise click.UsageError(
            f"{authority} is not in {known_hosts_path}. Check one of its fingerprints against one from a "
            f"trusted source, then pass it with --host-key. It offered:\n{_key_list(host_keys)}"
        )
    preferred = usable[0]
    typer.echo(
        f"The authenticity of host '{authority}' can't be established.\n"
        f"{key_type_label(preferred.key_type)} key fingerprint is {preferred.fingerprint}.",
        err=True,
    )
    confirm("Trust this key and continue?", abort=True, err=True)
    return preferred


def trust_git_host[Storage: GitLookupStorageConfig](
    files_client: FilesClient,
    *,
    workspace: str | None,
    storage: Storage,
    host_key: str | None,
    known_hosts_file: Path | None = None,
) -> Storage:
    """Return *storage* with ``known_hosts`` set to the one scanned key the caller trusts; the scan sends only the url."""
    scan = files_client.find_git_repository_files(
        workspace=workspace,
        body=FindGitRepositoryFilesRequest(storage=GitLookupStorageConfig(url=storage.url, known_hosts="")),
    ).data()
    chosen = choose_host_key(scan.host_keys, storage.remote, host_key=host_key, known_hosts_file=known_hosts_file)
    return storage.model_copy(update={"known_hosts": chosen.known_hosts_line})
