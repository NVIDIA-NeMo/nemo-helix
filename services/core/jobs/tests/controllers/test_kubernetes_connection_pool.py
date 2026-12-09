# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

from kubernetes import client
from nhx.core.jobs.controllers.backends.kubernetes import common as k8s_common


def test_kubernetes_connection_pool_floor_raises_small_default_without_shrinking_larger_pool(monkeypatch):
    original_default = client.Configuration.get_default_copy()
    monkeypatch.setattr(k8s_common, "load_incluster_config", lambda: None)
    try:
        small_cfg = client.Configuration()
        small_cfg.connection_pool_maxsize = 5
        client.Configuration.set_default(small_cfg)

        monkeypatch.setattr(k8s_common, "_load_kubernetes_config_once", False)
        k8s_common.load_kubernetes_config()
        assert (
            client.Configuration.get_default_copy().connection_pool_maxsize
            == k8s_common._MIN_KUBERNETES_CONNECTION_POOL_MAXSIZE
        )

        large_cfg = client.Configuration()
        large_cfg.connection_pool_maxsize = 64
        client.Configuration.set_default(large_cfg)

        monkeypatch.setattr(k8s_common, "_load_kubernetes_config_once", False)
        k8s_common.load_kubernetes_config()
        assert client.Configuration.get_default_copy().connection_pool_maxsize == 64
    finally:
        client.Configuration.set_default(original_default)
