# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""One-service hammer. Each call is one sample; a service error does not stop the loop."""

from __future__ import annotations

import hashlib
import logging
import os
from collections.abc import Callable
from typing import Protocol

from history import HistoryLog, classify
from nemo_helix_plugin.auth.access_keys.client import AccessKeysClient
from nemo_helix_plugin.auth.access_keys.types import AccessKeyCreateRequest
from nemo_helix_plugin.client.errors import NemoClientError, NemoHTTPError, raise_for_status
from nemo_helix_plugin.client.oidc import discover_nhx_config
from nemo_helix_plugin.client_provider import get_task_nemo_client
from nemo_helix_plugin.files.client import FilesClient
from nemo_helix_plugin.files.types import CreateFilesetRequest
from nemo_helix_plugin.iam.client import IAMClient
from nemo_helix_plugin.iam.types import AuthzRequest
from nemo_helix_plugin.secrets.client import SecretsClient
from nemo_helix_plugin.secrets.types import HelixSecretCreateRequest, HelixSecretUpdateRequest
from pydantic import SecretStr

ACCESS_KEY_TTL_SECONDS = 300
log = logging.getLogger("stress")

# One pass through a tuple works on one object per service: it is created first and deleted last.
FILE_OPS = (
    "fileset_create",
    "fileset_get",
    "fileset_list",
    "file_upload",
    "file_download",
    "file_list",
    "file_delete",
    "fileset_delete",
)
SECRET_OPS = ("create", "get", "list", "update", "value_read", "delete")
AUTH_OPS = ("discovery", "authz", "access_key_create", "access_key_list", "access_key_revoke")
OPERATIONS = {"files": FILE_OPS, "secrets": SECRET_OPS, "auth": AUTH_OPS}


class Operations(Protocol):
    def fileset_create(self, name: str) -> int: ...
    def fileset_get(self, name: str) -> int: ...
    def fileset_list(self) -> int: ...
    def fileset_delete(self, name: str) -> int: ...
    def file_upload(self, name: str, payload: bytes) -> int: ...
    def file_download(self, name: str) -> int: ...
    def file_list(self, name: str) -> int: ...
    def file_delete(self, name: str) -> int: ...
    def secret_create(self, name: str) -> int: ...
    def secret_get(self, name: str) -> int: ...
    def secret_list(self) -> int: ...
    def secret_update(self, name: str) -> int: ...
    def secret_delete(self, name: str) -> int: ...
    def secret_value(self, name: str) -> int: ...
    def discovery(self) -> int: ...
    def authz(self) -> int: ...
    def access_key_create(self) -> tuple[int, str, str | None]: ...
    def access_key_list(self) -> int: ...
    def access_key_revoke(self, jti: str) -> int: ...
    def cleanup(self) -> None: ...


def object_name(job: str, kind: str, iteration: int) -> str:
    """Name an object. The hammer passes the cycle number as the iteration."""
    digest = hashlib.sha256(f"{job}:{kind}:{iteration}".encode()).hexdigest()[:12]
    return f"w{digest}"


def run_hammer(
    *,
    service: str,
    duration: float,
    rate: float,
    payload: bytes,
    job: str,
    step: str,
    clock: Callable[[], float],
    sleep: Callable[[float], None],
    log: HistoryLog,
    calls: Operations,
    publish: Callable[[], None] | None = None,
) -> tuple[float, float]:
    """Round-robin the service's operations until the duration elapses."""
    operations = OPERATIONS[service]
    started = clock()
    deadline = started + duration
    last_publish = started
    index = 0
    samples = 0
    cycle_key: str | None = None
    interval = 1.0 / rate
    try:
        while clock() < deadline:
            operation = operations[index % len(operations)]
            index += 1
            began = clock()
            if operation == "access_key_create":
                status, token, cycle_key = calls.access_key_create()
                log.deny(token)
            elif operation == "access_key_revoke":
                status = calls.access_key_revoke(cycle_key) if cycle_key is not None else None
            else:
                status = _invoke(service, operation, calls, payload, job, index)
            latency = clock() - began
            fields = {"job": job, "step": step, "service": service}
            if status is None:
                log.write({**fields, "record": "skipped", "skipped_operation": operation, "reason": "no key created"})
            else:
                samples += 1
                log.write(
                    {
                        **fields,
                        "record": "operation",
                        "operation": operation,
                        "status": status,
                        "latency": latency,
                        "error_class": classify(service, operation, status),
                    }
                )
            if publish is not None and clock() - last_publish >= 30:
                publish()
                last_publish = clock()
            remaining = min(began + interval, deadline) - clock()
            if remaining > 0:
                sleep(remaining)
        elapsed = clock() - started
    finally:
        calls.cleanup()
    if elapsed <= 0:
        return 0.0, 0.0
    return samples / elapsed, elapsed


def _invoke(
    service: str,
    operation: str,
    calls: Operations,
    payload: bytes,
    job: str,
    iteration: int,
) -> int:
    cycle = (iteration - 1) // len(OPERATIONS[service])
    name = object_name(job, service, cycle)
    if service == "files":
        return _files(operation, calls, name, payload)
    if service == "secrets":
        return _secrets(operation, calls, name)
    return _auth(operation, calls)


def _files(operation: str, calls: Operations, name: str, payload: bytes) -> int:
    if operation == "fileset_create":
        return calls.fileset_create(name)
    if operation == "fileset_get":
        return calls.fileset_get(name)
    if operation == "fileset_list":
        return calls.fileset_list()
    if operation == "fileset_delete":
        return calls.fileset_delete(name)
    if operation == "file_upload":
        return calls.file_upload(name, payload)
    if operation == "file_download":
        return calls.file_download(name)
    if operation == "file_list":
        return calls.file_list(name)
    return calls.file_delete(name)


def _secrets(operation: str, calls: Operations, name: str) -> int:
    if operation == "create":
        return calls.secret_create(name)
    if operation == "get":
        return calls.secret_get(name)
    if operation == "list":
        return calls.secret_list()
    if operation == "update":
        return calls.secret_update(name)
    if operation == "delete":
        return calls.secret_delete(name)
    return calls.secret_value(name)


def _auth(operation: str, calls: Operations) -> int:
    if operation == "discovery":
        return calls.discovery()
    if operation == "authz":
        return calls.authz()
    return calls.access_key_list()


class LiveOperations:
    """SDK calls using the workload identity already mounted in the task."""

    def __init__(self, workspace: str) -> None:
        client = get_task_nemo_client("jobs", workspace=workspace)
        self._workspace = workspace
        self._client = client
        self._files = FilesClient.from_client(client)
        self._secrets = SecretsClient.from_client(client)
        self._iam = IAMClient.from_client(client)
        self._keys = AccessKeysClient.from_client(client)
        self._filesets: list[str] = []
        self._secrets_created: list[str] = []
        self._jtis: list[str] = []
        self._uploaded: list[tuple[str, str]] = []

    def fileset_create(self, name: str) -> int:
        status = self._status(
            lambda: self._files.create_fileset(
                workspace=self._workspace, body=CreateFilesetRequest(name=name), exist_ok=True
            ).data()
        )
        if 200 <= status < 300:
            self._filesets.append(name)
        return status

    def fileset_get(self, name: str) -> int:
        return self._status(lambda: self._files.get_fileset(workspace=self._workspace, name=name).data())

    def fileset_list(self) -> int:
        return self._status(
            lambda: raise_for_status(self._files.list_filesets(workspace=self._workspace).http_response)
        )

    def fileset_delete(self, name: str) -> int:
        status = self._status(lambda: self._files.delete_fileset(workspace=self._workspace, name=name).data())
        if 200 <= status < 300 and name in self._filesets:
            self._filesets.remove(name)
        return status

    def file_upload(self, name: str, payload: bytes) -> int:
        status = self._status(
            lambda: self._files.upload_file(workspace=self._workspace, name=name, path="blob", content=payload).data()
        )
        if 200 <= status < 300:
            self._uploaded.append((name, "blob"))
        return status

    def file_download(self, name: str) -> int:
        return self._status(lambda: self._files.download_file(workspace=self._workspace, name=name, path="blob").read())

    def file_list(self, name: str) -> int:
        return self._status(lambda: self._files.list_files(workspace=self._workspace, name=name).data())

    def file_delete(self, name: str) -> int:
        status = self._status(lambda: self._files.delete_file(workspace=self._workspace, name=name, path="blob").data())
        if 200 <= status < 300 and (name, "blob") in self._uploaded:
            self._uploaded.remove((name, "blob"))
        return status

    def secret_create(self, name: str) -> int:
        body = HelixSecretCreateRequest(name=name, value=SecretStr("payload"))
        status = self._status(lambda: self._secrets.create_secret(workspace=self._workspace, body=body).data())
        if 200 <= status < 300:
            self._secrets_created.append(name)
        return status

    def secret_get(self, name: str) -> int:
        return self._status(lambda: self._secrets.get_secret(workspace=self._workspace, name=name).data())

    def secret_list(self) -> int:
        return self._status(
            lambda: raise_for_status(self._secrets.list_secrets(workspace=self._workspace).http_response)
        )

    def secret_update(self, name: str) -> int:
        body = HelixSecretUpdateRequest(value=SecretStr("payload-next"))
        return self._status(lambda: self._secrets.update_secret(workspace=self._workspace, name=name, body=body).data())

    def secret_delete(self, name: str) -> int:
        status = self._status(lambda: self._secrets.delete_secret(workspace=self._workspace, name=name))
        if 200 <= status < 300 and name in self._secrets_created:
            self._secrets_created.remove(name)
        return status

    def secret_value(self, name: str) -> int:
        return self._status(lambda: self._secrets.access_secret(workspace=self._workspace, name=name).data())

    def discovery(self) -> int:
        try:
            found = discover_nhx_config(str(self._client.base_url))
        except (OSError, ValueError, NemoClientError):
            return 0
        return 200 if found.auth_enabled else 503

    def authz(self) -> int:
        body = AuthzRequest(input={"method": "GET", "path": f"/v2/workspaces/{self._workspace}/filesets"})
        return self._status(lambda: self._iam.evaluate_authorization(entrypoint="allow", body=body).data())

    def access_key_create(self) -> tuple[int, str, str | None]:
        try:
            created = self._keys.create_access_key(
                body=AccessKeyCreateRequest(
                    name=f"stress-test-{os.environ['NEMO_JOB_ID']}",
                    expires_in_seconds=ACCESS_KEY_TTL_SECONDS,
                    scope=["files"],
                )
            ).data()
        except NemoHTTPError as exc:
            return exc.status_code, "", None
        except NemoClientError:
            return 0, "", None
        self._jtis.append(created.jti)
        return 200, created.token, created.jti

    def access_key_list(self) -> int:
        return self._status(lambda: self._keys.list_access_keys().data())

    def access_key_revoke(self, jti: str) -> int:
        status = self._status(lambda: self._keys.revoke_access_key(jti=jti).data())
        if (200 <= status < 300 or status == 404) and jti in self._jtis:
            self._jtis.remove(jti)
        return status

    def cleanup(self) -> None:
        for jti in self._jtis[:]:
            status = self.access_key_revoke(jti)
            if not (200 <= status < 300 or status == 404):
                log.warning("could not revoke stress access key %s (status %d)", jti, status)
        for name in self._secrets_created:
            self._status(
                lambda secret_name=name: self._secrets.delete_secret(workspace=self._workspace, name=secret_name)
            )
        for fileset, path in self._uploaded:
            self._status(
                lambda fileset_name=fileset, object_path=path: self._files.delete_file(
                    workspace=self._workspace, name=fileset_name, path=object_path
                ).data()
            )
        for name in self._filesets:
            self._status(
                lambda fileset_name=name: self._files.delete_fileset(
                    workspace=self._workspace, name=fileset_name
                ).data()
            )

    def _status(self, call: Callable[[], object]) -> int:
        try:
            call()
        except NemoHTTPError as exc:
            return exc.status_code
        except NemoClientError:
            return 0
        return 200


def live_operations() -> LiveOperations:
    return LiveOperations(os.environ["NEMO_JOB_WORKSPACE"])
