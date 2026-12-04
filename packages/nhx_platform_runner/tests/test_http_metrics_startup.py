# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import logging
import os
import subprocess
import sys
from collections import defaultdict
from pathlib import Path
from unittest.mock import patch

import pytest
from fastapi import APIRouter, FastAPI, HTTPException
from fastapi.testclient import TestClient
from nhx.common.service import RouterConfig, Service
from nhx.platform_runner import config, server
from nhx.platform_runner.run import run_platform
from opentelemetry import metrics, trace
from opentelemetry.exporter.prometheus import PrometheusMetricReader
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.trace import TracerProvider
from prometheus_client.parser import text_string_to_metric_families


class _MetricsService(Service):
    def __init__(self, name: str) -> None:
        super().__init__(name=name, module_name="test.metrics_service")

    def get_routers(self) -> list[RouterConfig]:
        router = APIRouter()
        requests = metrics.get_meter(__name__).create_counter("test.service.requests")

        @router.get("/v2/workspaces/{workspace}/items/{name}")
        async def get_item(workspace: str, name: str) -> dict[str, str]:
            requests.add(1, {"service": self.name})
            if name == "unavailable":
                raise HTTPException(status_code=503, detail="Dependency unavailable")
            return {"workspace": workspace, "name": name}

        return [RouterConfig(router, tag="Test items", description="Test items")]


def _exercise_app(app: FastAPI, *, metrics_enabled: bool) -> None:
    with TestClient(app) as client:
        success = client.get("/apis/agents/v2/workspaces/demo/items/sample")
        assert success.status_code == 200
        assert success.json() == {"workspace": "demo", "name": "sample"}
        error = client.get("/apis/models/v2/workspaces/demo/items/unavailable")
        assert error.status_code == 503
        assert error.json() == {"detail": "Dependency unavailable"}
        scrape = client.get("/metrics")

    if not metrics_enabled:
        assert scrape.status_code == 404
        return

    assert scrape.status_code == 200
    samples = [sample for family in text_string_to_metric_families(scrape.text) for sample in family.samples]
    histogram_counts: defaultdict[tuple[str, str], float] = defaultdict(float)
    for sample in samples:
        if sample.name == "http_server_duration_milliseconds_count":
            histogram_counts[sample.labels["http_target"], sample.labels["http_status_code"]] += sample.value
    assert histogram_counts == {
        ("/apis/agents/v2/workspaces/{workspace}/items/{name}", "200"): 1,
        ("/apis/models/v2/workspaces/{workspace}/items/{name}", "503"): 1,
    }
    assert {
        sample.labels["service"]: sample.value for sample in samples if sample.name == "test_service_requests_total"
    } == {"agents": 1, "models": 1}


def _exercise_startup(mode: str, config_path: str) -> None:
    services = {name: _MetricsService(name) for name in ("agents", "models")}
    app_config = config.HelixAppConfig(services=tuple(services), config_path=config_path, host="127.0.0.1")
    with (
        patch.object(server, "get_available_services", return_value=services),
        patch.object(config, "get_available_services", return_value=services),
        patch.object(server, "get_available_controllers", return_value={}),
        patch.object(config, "get_available_controllers", return_value={}),
    ):
        if mode == "normal-cli":
            with patch.object(
                server, "uvicorn_run", side_effect=lambda app, **_: _exercise_app(app, metrics_enabled=True)
            ) as listener:
                run_platform(app_config)
            listener.assert_called_once()
            return

        if mode == "app-factory":
            _exercise_app(server.create_default_app(), metrics_enabled=True)
            return

        if mode == "embedded-with-host-providers":
            metrics.set_meter_provider(MeterProvider(metric_readers=[PrometheusMetricReader()]))
            trace.set_tracer_provider(TracerProvider())

        root_logger = logging.getLogger()
        root_logger.addHandler(logging.NullHandler())
        host_logging = (tuple(root_logger.handlers), root_logger.level)
        host_meter_provider = metrics.get_meter_provider()
        host_tracer_provider = trace.get_tracer_provider()

        app = server.build_platform_app(app_config)
        _exercise_app(app, metrics_enabled=mode != "embedded-default")

        assert (tuple(root_logger.handlers), root_logger.level) == host_logging
        assert trace.get_tracer_provider() is host_tracer_provider
        if mode != "embedded":
            assert metrics.get_meter_provider() is host_meter_provider


@pytest.mark.parametrize(
    "mode", ["normal-cli", "app-factory", "embedded", "embedded-with-host-providers", "embedded-default"]
)
def test_shared_http_metrics_across_startup_modes(mode: str, tmp_path: Path) -> None:
    config_path = tmp_path / "platform-config.yaml"
    config_path.write_text(
        "platform:\n  runtime: kubernetes\n  seed_on_startup: false\nauth:\n  enabled: false\n  oidc:\n    enabled: false\n"
    )
    env = {key: value for key, value in os.environ.items() if not key.startswith(("NHX_", "OTEL_"))}
    env.update(
        NHX_CONFIG_FILE_PATH=str(config_path),
        NHX_DATA_DIR=str(tmp_path / "data"),
        NHX_SERVICES="agents,models",
        NHX_CONTROLLERS=",",
        UVICORN_RELOAD="",
    )
    if mode != "embedded-default":
        env["OTEL_METRICS_EXPORTER"] = "prometheus"

    # OTel providers and the Prometheus registry are process-wide. Use separate
    # interpreters so the app can start normally while requests stay in-process via ASGI.
    result = subprocess.run(
        [sys.executable, __file__, mode, str(config_path)], capture_output=True, text=True, env=env, timeout=60
    )
    assert result.returncode == 0, f"{result.stdout}\n{result.stderr}"


if __name__ == "__main__":
    _exercise_startup(*sys.argv[1:])
