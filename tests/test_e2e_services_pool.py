# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import subprocess
from collections.abc import Callable, Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import httpx
import pytest
import yaml
from nemo_helix_plugin.client.client import NemoClient
from nemo_helix_plugin.jobs.execution_profiles import DockerJobExecutionProfile

import e2e.services_pool as services_pool
import e2e.services_pool_fixtures as services_pool_fixtures


def test_services_pool_client_uses_the_configured_gateway_ca(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    bundle = tmp_path / "gateway-ca.pem"
    monkeypatch.setenv("NHX_CLIENT_SSL_CERT_FILE", str(bundle))
    monkeypatch.delenv("NHX_ACCESS_TOKEN", raising=False)
    monkeypatch.delenv("NHX_CONTEXT_NAME", raising=False)
    observed: list[str | None] = []

    def make_transport(*, verify: str | None = None, **kwargs: Any) -> httpx.Client:
        observed.append(verify)
        return httpx.Client(transport=httpx.MockTransport(lambda request: httpx.Response(200)), **kwargs)

    monkeypatch.setattr(services_pool_fixtures, "httpx", SimpleNamespace(Client=make_transport))
    fixture_fn = cast(
        Callable[[str, services_pool.RunningServices], Iterator[NemoClient]],
        cast(Any, services_pool_fixtures.services_pool_client).__wrapped__,
    )
    instance = services_pool.RunningServices("https://gateway.test", log_path=None, proc=None, config_path=None)
    for client in fixture_fn(instance.url, instance):
        assert client.base_url == instance.url

    assert observed == [str(bundle)]


def test_docker_quickstart_runs_cpu_jobs_in_task_containers() -> None:
    config = yaml.safe_load((services_pool._E2E_REPO_ROOT / "e2e/quickstart/default.yaml").read_text())
    assert config["jobs"]["enable_subprocess_executor"] is False
    profiles = config["jobs"]["executors"]
    assert not any(profile["provider"] == "subprocess" and profile["profile"] == "default" for profile in profiles)
    default = next(profile for profile in profiles if (profile["provider"], profile["profile"]) == ("cpu", "default"))
    profile = DockerJobExecutionProfile.model_validate(default)
    assert profile.config.launcher_tool_path == "/tools/jobs-launcher"


def test_services_readiness_allows_slow_plugin_startup(monkeypatch) -> None:
    elapsed = 0.0

    def get_status(url: str, *, timeout: float) -> httpx.Response:
        nonlocal elapsed
        assert url == "http://localhost:8080/status"
        if elapsed == 0:
            elapsed = 90.0
            return httpx.Response(503)
        return httpx.Response(200)

    monkeypatch.setattr(services_pool, "time", SimpleNamespace(monotonic=lambda: elapsed, sleep=lambda _: None))
    monkeypatch.setattr(services_pool, "httpx", SimpleNamespace(get=get_status, RequestError=httpx.RequestError))
    proc = cast(subprocess.Popen[Any], SimpleNamespace(poll=lambda: None))

    assert services_pool._wait_for_healthy("http://localhost:8080", proc)


def test_render_e2e_config_for_docker_preserves_container_paths(tmp_path) -> None:
    config = {
        "jobs": {
            "executors": [
                {
                    "provider": "subprocess",
                    "config": {"working_directory": "/data/subprocess-jobs"},
                },
                {"provider": "gpu", "backend": "docker", "config": {"launcher_tool_path": "./checkout/jobs-launcher"}},
            ],
            "executor_defaults": {
                "docker": {"launcher_tool_path": "./checkout/jobs-launcher", "ttl_seconds_active": 1}
            },
        },
        "files": {"default_storage_config": {"type": "local", "path": "/data/files"}},
    }

    rendered = services_pool._render_e2e_config_for_backend(config, tmp_path, {"backend": "docker"}, "abc123")

    assert rendered["jobs"]["executors"][0]["config"]["working_directory"] == "/data/subprocess-jobs"
    assert rendered["files"]["default_storage_config"]["path"] == "/data/files"
    # The API image ships the jobs launcher at the default path, not where a checkout builds it.
    assert rendered["jobs"]["executors"][1]["config"] == {}
    assert rendered["jobs"]["executor_defaults"]["docker"] == {"ttl_seconds_active": 1}
    assert config["jobs"]["executors"][1]["config"]["launcher_tool_path"] == "./checkout/jobs-launcher"


def test_render_e2e_config_for_subprocess_rewrites_instance_paths(tmp_path) -> None:
    config = {
        "jobs": {
            "executors": [
                {
                    "provider": "subprocess",
                    "config": {"working_directory": ".tmp/e2e/subprocess-jobs"},
                }
            ]
        },
        "files": {"default_storage_config": {"type": "local", "path": ".tmp/e2e/files"}},
    }

    rendered = services_pool._render_e2e_config_for_backend(config, tmp_path, {"backend": "subprocess"}, "abc123")

    assert rendered["jobs"]["executors"][0]["config"]["working_directory"] == str(tmp_path / "subprocess-jobs")
    assert rendered["files"]["default_storage_config"]["path"] == str(tmp_path / "files")


def test_docker_backend_overrides_prefer_e2e_specific_env(monkeypatch) -> None:
    monkeypatch.setenv("IMAGE_REGISTRY", "ghcr.io/example/default")
    monkeypatch.setenv("BAKE_TAG", "default-tag")
    monkeypatch.setenv("NHX_E2E_IMAGE_REGISTRY", "ghcr.io/example/e2e")
    monkeypatch.setenv("NHX_E2E_IMAGE_TAG", "e2e-tag")

    overrides = services_pool._docker_backend_overrides()

    assert overrides == {
        "registry": "ghcr.io/example/e2e",
        "tag": "e2e-tag",
    }


def test_docker_backend_overrides_fall_back_to_ci_bake_env(monkeypatch) -> None:
    monkeypatch.delenv("NHX_E2E_IMAGE_REGISTRY", raising=False)
    monkeypatch.delenv("NHX_E2E_IMAGE_TAG", raising=False)
    monkeypatch.setenv("IMAGE_REGISTRY", "ghcr.io/example/default")
    monkeypatch.setenv("BAKE_TAG", "default-tag")

    overrides = services_pool._docker_backend_overrides()

    assert overrides == {
        "registry": "ghcr.io/example/default",
        "tag": "default-tag",
    }


def test_render_e2e_config_for_docker_compose_preserves_container_paths(tmp_path) -> None:
    config = {
        "jobs": {
            "executors": [
                {
                    "provider": "subprocess",
                    "config": {"working_directory": "/data/subprocess-jobs"},
                }
            ]
        },
        "files": {"default_storage_config": {"type": "local", "path": "/data/files"}},
    }

    rendered = services_pool._render_e2e_config_for_backend(config, tmp_path, {"backend": "docker_compose"}, "abc123")

    assert rendered["jobs"]["executors"][0]["config"]["working_directory"] == "/data/subprocess-jobs"
    assert rendered["files"]["default_storage_config"]["path"] == "/data/files"


def test_start_services_docker_compose_uses_auth_ready_url_override(tmp_path, monkeypatch) -> None:
    compose_file = tmp_path / "compose.yaml"
    compose_file.write_text("services: {}\n", encoding="utf-8")
    config_path = tmp_path / "config.yaml"
    config_path.write_text("{}\n", encoding="utf-8")
    captured_kwargs = {}

    class FakeDockerComposeBackend:
        def __init__(self, **kwargs) -> None:
            captured_kwargs.update(kwargs)
            self.service_url = kwargs["service_url"]

        def start(self) -> None:
            return None

        def stop(self) -> None:
            return None

        def write_logs(self, log_path) -> None:
            log_path.write_text("compose logs\n", encoding="utf-8")

    def fake_wait_for_auth_ready(url, proc) -> bool:
        raise AssertionError("docker compose auth readiness should use DockerComposeE2EBackend.wait_url")

    monkeypatch.setattr(services_pool, "DockerComposeE2EBackend", FakeDockerComposeBackend)
    monkeypatch.setattr(services_pool, "_wait_for_auth_ready", fake_wait_for_auth_ready)

    services = services_pool._start_services_docker_compose(
        config_path,
        {"auth": {"enabled": True}},
        {
            "backend": "docker_compose",
            "compose_file": str(compose_file),
            "service_url": "http://127.0.0.1:38080",
            "auth_ready_url": "${service_url}/health/gateway/ready",
            "wait_url": "http://127.0.0.1:38080/health/ready",
            "lifecycle": "fresh",
        },
        "abc123",
        tmp_path / "services.log",
    )

    assert captured_kwargs["wait_url"] == "http://127.0.0.1:38080/health/gateway/ready"
    assert captured_kwargs["wait_urls"] == ["http://127.0.0.1:38080/health/gateway/ready"]
    assert services.auth_enabled is True
    assert services.url == "http://127.0.0.1:38080"


def test_auth_ready_url_override_uses_url_probe_and_skips_default_probe(monkeypatch) -> None:
    calls = []

    def fake_wait_for_auth_ready_url(url, proc, *, env=None):
        calls.append(("url", url, proc, env))
        return True

    def fake_wait_for_auth_ready(url, proc):
        raise AssertionError("default auth probe should not run when auth_ready_url is configured")

    monkeypatch.setattr(services_pool, "_wait_for_auth_ready_url", fake_wait_for_auth_ready_url)
    monkeypatch.setattr(services_pool, "_wait_for_auth_ready", fake_wait_for_auth_ready)

    assert services_pool._wait_for_configured_auth_ready(
        "http://127.0.0.1:38080",
        None,
        {
            "backend": "subprocess",
            "auth_ready_url": "${service_url}/health/gateway/ready",
            "env": {"NHX_CLIENT_SSL_CERT_FILE": "/tmp/ca.crt"},
        },
    )

    assert calls == [
        (
            "url",
            "http://127.0.0.1:38080/health/gateway/ready",
            None,
            {"NHX_CLIENT_SSL_CERT_FILE": "/tmp/ca.crt"},
        )
    ]


def test_start_services_docker_compose_exposes_log_path_and_captures_logs_on_close(tmp_path, monkeypatch) -> None:
    compose_file = tmp_path / "compose.yaml"
    compose_file.write_text("services: {}\n", encoding="utf-8")
    config_path = tmp_path / "config.yaml"
    config_path.write_text("{}\n", encoding="utf-8")
    log_path = tmp_path / "services.log"
    events = []

    class FakeDockerComposeBackend:
        def __init__(self, **kwargs) -> None:
            self.service_url = kwargs["service_url"]

        def start(self) -> None:
            events.append("start")

        def stop(self) -> None:
            events.append("stop")

        def write_logs(self, path) -> None:
            events.append(("logs", path))
            path.write_text("compose logs\n", encoding="utf-8")

    monkeypatch.setattr(services_pool, "DockerComposeE2EBackend", FakeDockerComposeBackend)

    services = services_pool._start_services_docker_compose(
        config_path,
        {},
        {
            "backend": "docker_compose",
            "compose_file": str(compose_file),
            "service_url": "http://127.0.0.1:38080",
            "lifecycle": "fresh",
        },
        "abc123",
        log_path,
    )

    assert services.log_path == log_path
    assert services.close is not None

    services.close()

    assert events == ["start", ("logs", log_path), "stop"]
    assert log_path.read_text(encoding="utf-8") == "compose logs\n"


def test_start_services_docker_compose_resolves_dynamic_port_templates(tmp_path, monkeypatch) -> None:
    compose_file = tmp_path / "compose.yaml"
    compose_file.write_text("services: {}\n", encoding="utf-8")
    config_path = tmp_path / "config.yaml"
    config_path.write_text("stale: true\n", encoding="utf-8")
    captured_kwargs = {}

    class FakeDockerComposeBackend:
        def __init__(self, **kwargs) -> None:
            captured_kwargs.update(kwargs)
            self.service_url = kwargs["service_url"]

        def start(self) -> None:
            return None

        def stop(self) -> None:
            return None

        def write_logs(self, log_path) -> None:
            log_path.write_text("compose logs\n", encoding="utf-8")

    monkeypatch.setattr(services_pool, "DockerComposeE2EBackend", FakeDockerComposeBackend)
    monkeypatch.setattr(services_pool, "_find_free_port", lambda: 49123)
    monkeypatch.setattr(services_pool, "uuid", SimpleNamespace(uuid4=lambda: SimpleNamespace(hex="deadbeefcafebabe")))

    services = services_pool._start_services_docker_compose(
        config_path,
        {
            "auth": {
                "enabled": True,
                "oidc": {
                    "token_endpoint": "${gateway_url}/application/o/token/",
                },
            },
            "jobs": {
                "executors": [
                    {
                        "config": {
                            "storage": {
                                "additional_volume_mounts": [
                                    {
                                        "volume_name": "authentik-gateway-tls-${gateway_port}",
                                        "mount_path": "/etc/nhx/gateway-tls",
                                    }
                                ]
                            }
                        }
                    }
                ]
            },
        },
        {
            "backend": "docker_compose",
            "compose_file": str(compose_file),
            "compose_project_prefix": "authentik-e2e",
            "dynamic_ports": {
                "gateway": {
                    "host": "127.0.0.1",
                    "scheme": "https",
                }
            },
            "service_url": "${gateway_url}",
            "auth_ready_url": "${gateway_url}/health/gateway/ready",
            "env": {
                "AUTHENTIK_GATEWAY_PORT": "${gateway_port}",
                "AUTHENTIK_GATEWAY_TLS_VOLUME": "authentik-gateway-tls-${gateway_port}",
            },
            "lifecycle": "fresh",
        },
        "abc123",
        tmp_path / "services.log",
    )

    assert captured_kwargs["project_name"] == "authentik-e2e-abc123-deadbeef"
    assert captured_kwargs["service_url"] == "https://127.0.0.1:49123"
    assert captured_kwargs["wait_url"] == "https://127.0.0.1:49123/health/gateway/ready"
    assert captured_kwargs["wait_urls"] == ["https://127.0.0.1:49123/health/gateway/ready"]
    assert "dynamic_ports" not in captured_kwargs
    assert captured_kwargs["env"]["AUTHENTIK_GATEWAY_PORT"] == "49123"
    assert captured_kwargs["env"]["AUTHENTIK_GATEWAY_TLS_VOLUME"] == "authentik-gateway-tls-49123"
    rendered_config = services_pool.yaml.safe_load(config_path.read_text(encoding="utf-8"))
    assert rendered_config["auth"]["oidc"]["token_endpoint"] == "https://127.0.0.1:49123/application/o/token/"
    assert (
        rendered_config["jobs"]["executors"][0]["config"]["storage"]["additional_volume_mounts"][0]["volume_name"]
        == "authentik-gateway-tls-49123"
    )
    assert services.url == "https://127.0.0.1:49123"
    assert services.compose_project_name == "authentik-e2e-abc123-deadbeef"


def test_start_services_docker_compose_rejects_unfixed_dynamic_ports_with_reuse(tmp_path) -> None:
    compose_file = tmp_path / "compose.yaml"
    compose_file.write_text("services: {}\n", encoding="utf-8")
    config_path = tmp_path / "config.yaml"
    config_path.write_text("{}\n", encoding="utf-8")

    with pytest.raises(pytest.UsageError, match="dynamic_ports require explicit ports"):
        services_pool._start_services_docker_compose(
            config_path,
            {},
            {
                "backend": "docker_compose",
                "compose_file": str(compose_file),
                "dynamic_ports": {
                    "gateway": {
                        "host": "127.0.0.1",
                        "scheme": "https",
                    }
                },
                "service_url": "${gateway_url}",
                "lifecycle": "reuse",
            },
            "abc123",
            tmp_path / "services.log",
        )


def test_start_services_docker_compose_allows_fixed_dynamic_ports_with_reuse(tmp_path, monkeypatch) -> None:
    compose_file = tmp_path / "compose.yaml"
    compose_file.write_text("services: {}\n", encoding="utf-8")
    config_path = tmp_path / "config.yaml"
    config_path.write_text("stale: true\n", encoding="utf-8")
    captured_kwargs = {}

    class FakeDockerComposeBackend:
        def __init__(self, **kwargs) -> None:
            captured_kwargs.update(kwargs)
            self.service_url = kwargs["service_url"]

        def start(self) -> None:
            return None

        def stop(self) -> None:
            return None

        def write_logs(self, log_path) -> None:
            log_path.write_text("compose logs\n", encoding="utf-8")

    monkeypatch.setattr(services_pool, "DockerComposeE2EBackend", FakeDockerComposeBackend)

    services = services_pool._start_services_docker_compose(
        config_path,
        {
            "auth": {
                "enabled": True,
                "oidc": {
                    "token_endpoint": "${gateway_url}/application/o/token/",
                },
            },
        },
        {
            "backend": "docker_compose",
            "compose_file": str(compose_file),
            "compose_project_name": "authentik-e2e-reuse",
            "dynamic_ports": {
                "gateway": {
                    "host": "127.0.0.1",
                    "port": "18080",
                    "scheme": "https",
                }
            },
            "service_url": "${gateway_url}",
            "auth_ready_url": "${gateway_url}/health/gateway/ready",
            "env": {
                "AUTHENTIK_GATEWAY_PORT": "${gateway_port}",
            },
            "lifecycle": "reuse",
        },
        "abc123",
        tmp_path / "services.log",
    )

    assert captured_kwargs["project_name"] == "authentik-e2e-reuse"
    assert captured_kwargs["service_url"] == "https://127.0.0.1:18080"
    assert captured_kwargs["wait_url"] == "https://127.0.0.1:18080/health/gateway/ready"
    assert captured_kwargs["wait_urls"] == ["https://127.0.0.1:18080/health/gateway/ready"]
    assert captured_kwargs["env"]["AUTHENTIK_GATEWAY_PORT"] == "18080"
    rendered_config = services_pool.yaml.safe_load(config_path.read_text(encoding="utf-8"))
    assert rendered_config["auth"]["oidc"]["token_endpoint"] == "https://127.0.0.1:18080/application/o/token/"
    assert services.compose_project_name == "authentik-e2e-reuse"


def test_docker_compose_generated_config_uses_repo_cache(tmp_path, tmp_path_factory, monkeypatch) -> None:
    monkeypatch.setattr(services_pool, "_E2E_REPO_ROOT", tmp_path)
    pool = services_pool.E2EServicesPool()
    pool.bind_tmp_path_factory(tmp_path_factory)
    state = services_pool.ModuleConfigState(
        module_id="tests/test_compose.py",
        key=services_pool.ServicesPoolKey(config_hash="composehash"),
        config_path=None,
        config_data={"auth": {"enabled": True}},
        harness_config={
            "backend": "docker_compose",
            "compose_file": "compose.yaml",
            "service_url": "http://127.0.0.1:38080",
            "lifecycle": "fresh",
        },
        config_layers=(),
        auth_enabled=True,
    )

    materialized = pool._materialize_config_path(state)

    assert materialized.config_path is not None
    assert materialized.config_path.is_file()
    assert materialized.config_path.is_relative_to(tmp_path / ".pytest_cache" / "e2e-services")
    assert services_pool.yaml.safe_load(materialized.config_path.read_text(encoding="utf-8")) == {
        "auth": {"enabled": True}
    }


def test_release_for_module_clears_active_binding_while_shared_service_remains(tmp_path) -> None:
    pool = services_pool.E2EServicesPool()
    key = services_pool.ServicesPoolKey(config_hash="shared")
    module_a = cast(pytest.Module, SimpleNamespace(nodeid="tests/test_a.py"))
    module_b = cast(pytest.Module, SimpleNamespace(nodeid="tests/test_b.py"))

    for module in (module_a, module_b):
        pool._module_states[module.nodeid] = services_pool.ModuleConfigState(
            module_id=module.nodeid,
            key=key,
            config_path=None,
            config_data={},
            harness_config={"backend": "subprocess"},
            config_layers=(),
            auth_enabled=False,
        )
        pool._active_service_key_by_module[module.nodeid] = key

    pool._remaining_modules_by_key[key] = {module_a.nodeid, module_b.nodeid}
    pool._running_by_key[key] = services_pool.RunningServices(
        url="http://127.0.0.1:8080",
        log_path=tmp_path / "services.log",
        proc=None,
        config_path=None,
        key=key,
    )

    pool.release_for_module(module_a)

    assert pool.describe_active_module_binding(module_a.nodeid) is None
    module_b_binding = pool.describe_active_module_binding(module_b.nodeid)
    assert module_b_binding is not None
    assert module_b_binding["service_url"] == "http://127.0.0.1:8080"


def test_acquire_for_module_reregisters_released_owner_before_next_release(tmp_path, monkeypatch) -> None:
    pool = services_pool.E2EServicesPool()
    key = services_pool.ServicesPoolKey(config_hash="shared")
    module_a = cast(pytest.Module, SimpleNamespace(nodeid="tests/test_a.py"))
    module_b = cast(pytest.Module, SimpleNamespace(nodeid="tests/test_b.py"))
    terminated = []

    for module in (module_a, module_b):
        pool._module_states[module.nodeid] = services_pool.ModuleConfigState(
            module_id=module.nodeid,
            key=key,
            config_path=tmp_path / "platform.yaml",
            config_data={},
            harness_config={"backend": "subprocess"},
            config_layers=(),
            auth_enabled=False,
        )

    running_services = services_pool.RunningServices(
        url="http://127.0.0.1:8080",
        log_path=tmp_path / "services.log",
        proc=None,
        config_path=tmp_path / "platform.yaml",
        key=key,
    )
    pool._remaining_modules_by_key[key] = {module_a.nodeid, module_b.nodeid}
    pool._running_by_key[key] = running_services
    monkeypatch.setattr(pool, "_terminate_services", terminated.append)

    pool.release_for_module(module_a)
    reacquired = pool.acquire_for_module(module_a)
    pool.release_for_module(module_b)

    assert reacquired is running_services
    assert terminated == []
    module_a_binding = pool.describe_active_module_binding(module_a.nodeid)
    assert module_a_binding is not None
    assert module_a_binding["service_url"] == "http://127.0.0.1:8080"


@pytest.mark.parametrize(
    ("config_layers", "auth_enabled"),
    [
        # Kubernetes customizer smoke installs the cluster with auth and passes this config.
        (["e2e/quickstart/auth.yaml"], True),
        ([{"auth": {"enabled": False}}], False),
    ],
)
def test_acquire_for_external_cluster_takes_auth_from_config(monkeypatch, config_layers, auth_enabled) -> None:
    """An external cluster starts nothing locally; the config only decides whether to send admin headers."""
    monkeypatch.setenv("NHX_BASE_URL", "http://cluster.example:8080")
    pool = services_pool.E2EServicesPool()

    services = pool.acquire_for_config("tests/test_external.py", config_layers, {"backend": "subprocess"})

    assert services.url == "http://cluster.example:8080"
    assert services.proc is None
    assert services.auth_enabled is auth_enabled


def test_describe_active_module_binding_ignores_stale_active_key() -> None:
    pool = services_pool.E2EServicesPool()
    key = services_pool.ServicesPoolKey(config_hash="shared")
    module_id = "tests/test_released.py"
    pool._active_service_key_by_module[module_id] = key
    pool._remaining_modules_by_key[key] = {"tests/test_other.py"}
    pool._running_by_key[key] = services_pool.RunningServices(
        url="http://127.0.0.1:8080",
        log_path=None,
        proc=None,
        config_path=None,
        key=key,
    )

    assert pool.describe_active_module_binding(module_id) is None


def test_read_services_log_tail_streams_last_failure_lines(tmp_path: Path) -> None:
    class StreamingPath(Path):
        def read_text(self, *args, **kwargs) -> str:
            raise AssertionError("services log tail should not materialize the full log with read_text")

    log_path = StreamingPath(tmp_path / "services.log")
    lines = [f"line {index}\n" for index in range(services_pool_fixtures._TAIL_LINES_ON_FAILURE + 3)]
    log_path.write_text("".join(lines), encoding="utf-8")

    assert (
        services_pool_fixtures._read_services_log_tail(log_path)
        == lines[-services_pool_fixtures._TAIL_LINES_ON_FAILURE :]
    )


def test_register_services_pool_items_groups_tests_by_pool_for_xdist() -> None:
    pool = services_pool.E2EServicesPool()
    for module_id, config_hash in (("e2e/test_a.py", "aaa"), ("e2e/test_b.py", "aaa"), ("e2e/test_c.py", "ccc")):
        pool._module_states[module_id] = services_pool.ModuleConfigState(
            module_id=module_id,
            key=services_pool.ServicesPoolKey(config_hash=config_hash),
            config_path=None,
            config_data={},
            harness_config={"backend": "subprocess"},
            config_layers=(),
            auth_enabled=False,
        )
    config = SimpleNamespace(stash=pytest.Stash())
    config.stash[services_pool_fixtures._services_pool_manager_key] = pool

    def make_item(module_id: str, fixturenames: list[str]) -> SimpleNamespace:
        module = SimpleNamespace(nodeid=module_id)
        item = SimpleNamespace(fixturenames=fixturenames, markers=[])
        item.getparent = lambda cls: module
        item.add_marker = item.markers.append
        return item

    items = [
        make_item("e2e/test_a.py", ["client", "workspace"]),
        make_item("e2e/test_b.py", ["nhx_base_url"]),
        make_item("e2e/test_c.py", ["_services_instance"]),
        make_item("e2e/test_d.py", ["platform"]),
    ]
    pool._module_states["e2e/test_d.py"] = pool._module_states["e2e/test_c.py"]

    services_pool_fixtures.register_services_pool_items(cast(pytest.Config, config), cast(list[pytest.Item], items))

    groups = [item.markers[0].kwargs["name"] for item in items]
    assert groups == ["e2e-pool-aaa", "e2e-pool-aaa", "e2e-pool-ccc", "e2e/test_d.py"]


def test_xdist_workers_share_one_docker_platform(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    closed: list[str] = []
    started: list[str] = []

    def start() -> services_pool.RunningServices:
        started.append("platform")
        return services_pool.RunningServices(
            url="http://localhost:9000",
            log_path=None,
            proc=None,
            config_path=tmp_path / "platform.yaml",
            close=lambda: closed.append("platform"),
            docker_network_name="e2e-net",
        )

    monkeypatch.delenv("PYTEST_XDIST_WORKER", raising=False)
    assert services_pool._shares_platform_across_workers({"backend": "docker"}) is False
    monkeypatch.setenv("PYTEST_XDIST_WORKER", "gw0")
    assert services_pool._shares_platform_across_workers({"backend": "docker"}) is True
    assert services_pool._shares_platform_across_workers({"backend": "subprocess"}) is False
    owner = services_pool._acquire_shared_platform(tmp_path, "abc123", start)
    monkeypatch.setenv("PYTEST_XDIST_WORKER", "gw1")
    attached = services_pool._acquire_shared_platform(tmp_path, "abc123", start)

    # The second worker attaches to the first worker's platform instead of starting its own.
    assert started == ["platform"]
    assert attached.url == owner.url
    assert attached.docker_network_name == "e2e-net"
    assert attached.close is None

    services_pool._release_shared_platform(attached)
    assert closed == []
    services_pool._release_shared_platform(owner)
    assert closed == ["platform"]
    assert not (tmp_path / "e2e-platform-abc123.json").exists()
