# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import base64
import runpy
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from kubernetes.client import CoreV1Api
from kubernetes.client.exceptions import ApiException

ensure_key = runpy.run_path(str(Path(__file__).resolve().parents[2] / "k8s/helm/files/session_key.py"))["ensure_key"]


def test_install_then_upgrade_preserves_session_key():
    api = Mock(spec=CoreV1Api)
    api.read_namespaced_secret.side_effect = ApiException(status=404)
    ensure_key(api, "ns", "session", True)
    namespace, body = api.create_namespaced_secret.call_args.args
    assert namespace == "ns" and body["immutable"]
    text = base64.b64decode(body["data"]["session-encryption-key"], validate=True)
    assert len(base64.b64decode(text, validate=True)) == 32
    api.read_namespaced_secret.side_effect = None
    api.read_namespaced_secret.return_value = SimpleNamespace(data=body["data"])
    ensure_key(api, "ns", "session", False)
    ensure_key(api, "ns", "session", True)
    assert api.create_namespaced_secret.call_count == 1
    api.replace_namespaced_secret.assert_not_called()
    api.patch_namespaced_secret.assert_not_called()


def test_missing_on_upgrade_fails_without_creating_key():
    api = Mock(spec=CoreV1Api)
    api.read_namespaced_secret.side_effect = ApiException(status=404)
    with pytest.raises(ValueError, match="restore"):
        ensure_key(api, "ns", "session", False)
    api.create_namespaced_secret.assert_not_called()


@pytest.mark.parametrize("install", [True, False])
def test_invalid_existing_key_is_not_replaced(install):
    api = Mock(spec=CoreV1Api)
    api.read_namespaced_secret.return_value = SimpleNamespace(data={"session-encryption-key": "!"})
    with pytest.raises(ValueError):
        ensure_key(api, "ns", "session", install)
    api.create_namespaced_secret.assert_not_called()
    api.patch_namespaced_secret.assert_not_called()
    api.replace_namespaced_secret.assert_not_called()
