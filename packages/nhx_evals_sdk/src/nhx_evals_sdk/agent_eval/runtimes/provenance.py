# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Credential-looking values in free-form runner settings: redacted before they are recorded as
provenance, and detected before they are forwarded to a harness that would persist them itself."""

from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Any

_SECRET_KEY_MARKERS = (
    "api_key",
    "apikey",
    "access_key",
    "private_key",
    "token",
    "secret",
    "password",
    "passwd",
    "passphrase",
    "credential",
    "authorization",
)
_REDACTED = "<redacted>"
_ENV_TEMPLATE = re.compile(r"\$\{[^}]+\}")
#: A marker standing as a word in a path: ``api_keys`` matches, ``tokenizer`` does not.
_SECRET_KEY_MARKER_RE = re.compile(
    r"(?<![a-z0-9])(?:" + "|".join(re.escape(marker) for marker in _SECRET_KEY_MARKERS) + r")s?(?![a-z0-9])"
)
#: A path segment that counts tokens rather than holding one: ``max_tokens``, ``max_output_tokens``. The
#: plural alone is not enough -- ``api_tokens`` and ``GITHUB_TOKENS`` hold credentials, and Harbor's own
#: scrubber exempts every ``*TOKENS`` key, so this check is all that stands before them.
_TOKEN_BUDGET_SEGMENT_RE = re.compile(r"(?:max|min|num|n|total|limit)_(?:[a-z0-9]+_)*tokens")
#: Where one camelCase word ends and the next begins: ``client|Secret``, ``HF|Token``.
_CAMEL_CASE_BOUNDARY = re.compile(r"(?<=[a-z0-9])(?=[A-Z])|(?<=[A-Z])(?=[A-Z][a-z])")
#: Issued-token shapes, for values whose key says nothing. A prefix ending in ``-`` or ``_`` delimits
#: itself and needs no length: nothing ordinary reads as ``glpat-`` at the start of a value. A prefix
#: that is a bare run of letters does not, and runs into real words — ``ASIA`` a region, ``AIza`` the
#: surname Aizawa — so those carry their full body length and a closing boundary instead.
_CREDENTIAL_VALUE = re.compile(
    r"(?:^|[\s:=])"
    r"(?:nvapi-|sk-|hf_|ghp_|gho_|github_pat_|glpat-|xox[bpa]-|xapp-|-----BEGIN"
    r"|(?:AKIA|ASIA)[0-9A-Z]{16}(?![0-9A-Z])"
    r"|AIza[0-9A-Za-z_-]{35}(?![0-9A-Za-z_-]))"
)
_CREDENTIAL_VALUE_MIN_CHARS = 16


_ENV_VAR_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*\Z")
#: Fabric's fields that hold the *name* of an environment variable rather than a value.
_VARIABLE_NAME_FIELDS = frozenset({"api_key_env", "client_secret_env", "header_env"})
#: Key suffixes for settings that say where a credential is kept (such as a mounted secret's file), not what it is.
_LOCATION_SUFFIXES = ("_file", "_path")
#: What such a setting's value must look like: an absolute path with at least two plain segments, such as
#: ``/etc/sandbox/token``. A single segment, or the ``+`` and ``=`` that base64 secrets carry, doesn't qualify.
_ABSOLUTE_PATH = re.compile(r"(?:/[A-Za-z0-9._@-]+){2,}\Z")


def _names_a_location(path: str, value: Any) -> bool:
    """Whether the setting at ``path`` says where a credential is kept, such as a mounted secret's file.

    Pointing a setting at the file that holds a secret is how the secret stays out of configs and logs, so
    these settings skip the check on their key's name. Both halves must hold:

    - The key ends in ``_file`` or ``_path``, such as a sandbox backend's ``token_file``.
    - The value reads as a real path, and no part of it reads as an issued token. Parts are split at slashes
      and dots, since issued tokens carry neither, so a token pasted as a directory or file name is refused,
      with an extension or without (``/run/secrets/nvapi-....txt``). A file merely named like a token
      (``/run/secrets/hf_access_token.txt``) is fine.
    """
    field = path.rpartition(".")[2].casefold()
    if not field.endswith(_LOCATION_SUFFIXES):
        return False
    if not isinstance(value, str) or _ABSOLUTE_PATH.fullmatch(value) is None:
        return False

    return not any(is_credential_value(part) for part in re.split(r"[/.]", value))


def _names_a_variable(path: str, value: Any) -> bool:
    """Whether ``path`` is one of Fabric's variable-name fields holding something shaped like a name.

    The exemption needs both halves. Matching the field by name rather than by an ``_env`` suffix keeps
    a user's own ``environment.env.MY_API_KEY_ENV`` entry -- a value under a key they chose -- inside
    the checks, and a token written where a name belongs takes the ordinary marker route too.
    """
    head, _, field = path.rpartition(".")
    return (
        field in _VARIABLE_NAME_FIELDS
        and head.rpartition(".")[2] != "env"
        and isinstance(value, str)
        and _ENV_VAR_NAME.fullmatch(value) is not None
    )


def redact_credentials(settings: Mapping[str, Any], _prefix: str = "") -> dict[str, Any]:
    """Redact credential-looking values from free-form settings before they are recorded as provenance.

    Runner configs carry escape hatches forwarded verbatim to the harness (Gym's ``hydra_params``,
    Harbor's ``agent_kwargs``), so nothing stops a caller passing ``{"model": {"api_key": "sk-..."}}``.
    ``RunnerInfo.config`` is persisted into the run bundle, so a value that looks like a credential
    must not be written there.

    The *key* is always kept — knowing that a run set ``model.api_key`` is useful provenance; knowing
    the value is a leak. Matching is on the full dotted path, so a marker anywhere in it redacts, and
    nesting cannot hide a credential behind an innocuous leaf name.

    Lists are walked too, since a mapping inside one — ``{"models": [{"api_key": "sk-..."}]}`` —
    reaches the harness just as a nested mapping does. The index contributes no path segment: what
    marks a value as a credential is the key it sits under, not where in a list it happens to fall.

    A ``*_env`` key names the variable a harness should read rather than holding its value, so the key
    marker does not apply to it; the value-shape check still does.
    """
    redacted: dict[str, Any] = {}
    for key, value in settings.items():
        path = f"{_prefix}{key}"
        if isinstance(value, Mapping):
            redacted[key] = redact_credentials(value, f"{path}.")
        elif not _names_a_variable(path, value) and any(marker in path.casefold() for marker in _SECRET_KEY_MARKERS):
            redacted[key] = _REDACTED
        elif isinstance(value, (list, tuple)):
            redacted[key] = [_redact_list_item(item, path) for item in value]
        elif is_credential_value(value):
            redacted[key] = _REDACTED
        else:
            redacted[key] = value
    return redacted


def _redact_list_item(item: Any, path: str) -> Any:
    """Redact inside one element of a list-valued setting. See :func:`redact_credentials`."""
    if isinstance(item, Mapping):
        return redact_credentials(item, f"{path}.")
    if isinstance(item, (list, tuple)):
        return [_redact_list_item(nested, path) for nested in item]
    return _REDACTED if is_credential_value(item) else item


def credential_shaped_settings(settings: Mapping[str, Any]) -> list[str]:
    """Dotted paths in ``settings`` holding a plaintext value that looks like a credential.

    The counterpart to :func:`redact_credentials`, for settings that are not merely *recorded* but
    forwarded into a harness that persists them itself. Redaction cannot help there: the harness
    needs the real value to run, so the only way to keep it off disk is to refuse it at the edge.

    Paths are built as :func:`redact_credentials` builds them, and lists are walked the same way
    without contributing an index. These narrowings apply, because refusing a run is less forgiving
    than redacting a record:

    * Only non-empty strings qualify. Redacting an integer costs nothing; rejecting one would refuse
      a legitimate run.
    * A marker must stand as a word in the path. ``tokenizer`` is a plausible kwarg and not a
      credential, where redaction can afford to match it.
    * ``${NAME}`` templates pass. Naming a credential without carrying its value is the supported
      route, so it is what a rejected caller is redirected to.
    * A ``*_env`` key passes the marker check: it names the variable to read, as Fabric's
      ``models.*.api_key_env`` does. Its value is still checked for an issued-token shape.
    * A ``*_file`` or ``*_path`` key holding a real path passes the marker check too: it says where
      a credential is kept, as a sandbox backend's ``token_file`` does. Its value is still checked
      for an issued-token shape.

    A value carrying a recognised issued-token shape is reported whatever its key, since an ``env``
    mapping forwarded to a harness names its own variables.
    """
    exposed = [path for key, value in settings.items() for path in _exposed_paths(key, value)]
    return list(dict.fromkeys(exposed))


def _exposed_paths(path: str, value: Any) -> list[str]:
    """Paths exposed by one setting. See :func:`credential_shaped_settings`."""
    if isinstance(value, Mapping):
        return [nested for key, item in value.items() for nested in _exposed_paths(f"{path}.{key}", item)]
    if isinstance(value, (list, tuple)):
        return [nested for item in value for nested in _exposed_paths(path, item)]
    if not isinstance(value, str) or not value or _ENV_TEMPLATE.fullmatch(value):
        return []
    # A key named like a credential is refused, unless it only names where the credential is.
    names_instead_of_holding = _names_a_variable(path, value) or _names_a_location(path, value)
    if not names_instead_of_holding and _marks_a_credential(path):
        return [path]

    # Whatever the key, a value shaped like an issued token is refused.
    return [path] if is_credential_value(value) else []


def _marks_a_credential(path: str) -> bool:
    """Whether a marker stands as a word somewhere in ``path``, token-budget segments set aside.

    The path is checked as written and with its camelCase words split. ``clientSecret`` shows its marker only
    once split (``client_secret``), while ``passPhrase`` and ``APIkey`` show theirs only as written
    (``passphrase``, ``apikey``).
    """
    for words in (path.casefold(), _CAMEL_CASE_BOUNDARY.sub("_", path).casefold()):
        segments = [segment for segment in words.split(".") if not _TOKEN_BUDGET_SEGMENT_RE.fullmatch(segment)]
        if _SECRET_KEY_MARKER_RE.search(".".join(segments)) is not None:
            return True
    return False


def is_credential_value(value: Any) -> bool:
    """Whether a scalar carries a recognised issued-token shape, whatever key it sits under.

    Shared by detection and redaction so the two cannot drift: a value refused at a config edge must
    also be one that never reaches the run bundle, and the runtimes that redact without refusing
    (Gym's ``hydra_params`` and ``env_vars``) have nothing else standing between them and a leak.
    """
    if not isinstance(value, str) or len(value) < _CREDENTIAL_VALUE_MIN_CHARS:
        return False
    return not _ENV_TEMPLATE.fullmatch(value) and bool(_CREDENTIAL_VALUE.search(value))


def require_no_plaintext_credentials(settings: Mapping[str, Any], *, field: str, alternative: str) -> None:
    """Raise if ``settings`` would hand a harness a plaintext credential it persists to disk.

    Harbor copies the settings it is given into the job directory's ``config.json`` and ``lock.json``
    and into every trial's ``config.json``, ``lock.json``, ``result.json`` and agent run spec. Six
    durable files from one run, one of which is the result a user attaches to a bug report.
    """
    exposed = credential_shaped_settings(settings)
    if not exposed:
        return
    raise ValueError(
        f"these `{field}` entries look like plaintext credentials, and the harness persists them "
        f"unredacted across the job directory (config.json, lock.json, and every trial's result.json): "
        f"{', '.join(exposed)}. Name the variable in `{alternative}` instead, so the harness is handed a "
        "`${NAME}` template and resolves the value when it creates the agent."
    )
