# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Operator configuration: what is refused when the platform starts, rather than at every build."""

from __future__ import annotations

import pytest
from nemo_builder_plugin.config import BuilderConfig, RemoteConfig
from pydantic import ValidationError


class TestRegistry:
    def test_a_registry_with_a_path_is_rejected(self) -> None:
        with pytest.raises(ValidationError, match="without a path"):
            BuilderConfig(registry="us-central1-docker.pkg.dev/proj/repo")

    def test_a_registry_host_is_lowercased(self) -> None:
        assert BuilderConfig(registry="Reg.Example.com:5000").registry == "reg.example.com:5000"

    def test_a_registry_is_reached_over_https_by_default(self) -> None:
        config = BuilderConfig(registry="reg.example.com")
        assert config.registry_plain_http is False
        assert BuilderConfig(registry="https://reg.example.com").registry_plain_http is False

    def test_an_http_registry_is_stored_as_its_host(self) -> None:
        config = BuilderConfig(registry="http://registry.ns.svc.cluster.local:5000")
        assert config.registry == "registry.ns.svc.cluster.local:5000"
        assert config.registry_plain_http is True

    def test_an_http_registry_can_come_from_the_environment(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("NEMO_BUILDER_REGISTRY", "http://registry.local:5000")
        config = BuilderConfig()
        assert (config.registry, config.registry_plain_http) == ("registry.local:5000", True)

    def test_another_scheme_is_refused(self) -> None:
        with pytest.raises(ValidationError, match="http:// or https://"):
            BuilderConfig(registry="oci://reg.example.com")

    def test_the_prefix_is_normalized_and_checked(self) -> None:
        assert BuilderConfig(repository_prefix="/proj/artifacts/").repository_prefix == "proj/artifacts"
        with pytest.raises(ValidationError, match="repository"):
            BuilderConfig(repository_prefix="proj/../elsewhere")


class TestThePushStepsSecrets:
    def test_each_has_a_name_a_workspace_can_create_it_under(self) -> None:
        config = BuilderConfig()
        names = (config.registry_username_secret, config.registry_password_secret, config.signing_key_secret)
        assert names == ("builder-registry-username", "builder-registry-password", "builder-signing-key")

    def test_an_empty_name_is_refused(self) -> None:
        with pytest.raises(ValidationError, match="signing_key_secret"):
            BuilderConfig(signing_key_secret="")

    def test_each_can_be_turned_off(self) -> None:
        config = BuilderConfig(registry_username_secret=None, registry_password_secret=None, signing_key_secret=None)
        assert config.registry_username_secret is config.registry_password_secret is config.signing_key_secret is None

    def test_half_a_credential_is_refused(self) -> None:
        with pytest.raises(ValidationError, match="set together"):
            BuilderConfig(registry_password_secret=None)

    @pytest.mark.parametrize("name", ["builder-signing-key", "system/builder-signing-key"])
    def test_a_bare_or_workspace_qualified_name_is_accepted(self, name: str) -> None:
        assert BuilderConfig(signing_key_secret=name).signing_key_secret == name

    @pytest.mark.parametrize("field", ["registry_username_secret", "registry_password_secret", "signing_key_secret"])
    @pytest.mark.parametrize("name", ["a/b/c", "/builder-signing-key", "system/", "system//key"])
    def test_a_name_jobs_could_not_resolve_is_refused_at_load(self, field: str, name: str) -> None:
        with pytest.raises(ValidationError, match=field):
            BuilderConfig.model_validate({field: name})


class TestTheSandbox:
    def test_the_section_can_come_from_one_environment_variable(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("NEMO_BUILDER_SANDBOX", '{"image": "kaniko:1", "dns_nameservers": ["10.0.0.53"]}')
        sandbox = BuilderConfig().sandbox
        assert (sandbox.image, sandbox.dns_nameservers) == ("kaniko:1", ["10.0.0.53"])

    def test_a_misspelt_setting_is_refused(self) -> None:
        with pytest.raises(ValidationError, match="imgae"):
            BuilderConfig.model_validate({"sandbox": {"imgae": "kaniko:1"}})


class TestTheDefaultArchitecture:
    def test_it_is_amd64_unless_set(self) -> None:
        assert BuilderConfig().default_platform == "linux/amd64"
        assert BuilderConfig(default_platform="linux/arm64").default_platform == "linux/arm64"

    def test_it_is_named_as_buildkit_names_it(self) -> None:
        assert BuilderConfig(default_platform="Linux/AARCH64").default_platform == "linux/arm64"

    @pytest.mark.parametrize("bad", ["arm64", "linux/", "linux/arm64/v8/x", "linux/x_y"])
    def test_it_must_be_os_and_architecture(self, bad: str) -> None:
        with pytest.raises(ValidationError):
            BuilderConfig(default_platform=bad)


class TestMaxConcurrentBuilds:
    """Deprecated since 0.11: Jobs' build profile limits cap builds instead."""

    def test_a_0_10_config_that_sets_it_still_loads_and_warns(self, caplog: pytest.LogCaptureFixture) -> None:
        BuilderConfig(max_concurrent_builds=3)
        assert "max_concurrent_builds is deprecated and ignored" in caplog.text

    def test_its_environment_variable_still_loads_and_warns(
        self, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        monkeypatch.setenv("NEMO_BUILDER_MAX_CONCURRENT_BUILDS", "3")
        BuilderConfig()
        assert "max_concurrent_builds is deprecated and ignored" in caplog.text

    def test_a_config_without_it_doesnt_warn(self, caplog: pytest.LogCaptureFixture) -> None:
        BuilderConfig()
        assert "max_concurrent_builds" not in caplog.text


class TestRemote:
    REMOTE = {"registry": "reg.example.com", "repository": "builds", "profile": "p", "image": "i", "command": ["c"]}

    def test_the_backend_is_in_cluster_unless_set(self) -> None:
        assert BuilderConfig().backend == "in-cluster"
        assert BuilderConfig(backend="remote").backend == "remote"
        with pytest.raises(ValidationError, match="backend"):
            BuilderConfig.model_validate({"backend": "execution"})

    def test_the_registry_and_repository_are_checked(self) -> None:
        with pytest.raises(ValidationError, match="without a path"):
            BuilderConfig.model_validate({"remote": self.REMOTE | {"registry": "reg.example.com/builds"}})
        with pytest.raises(ValidationError, match="repository"):
            BuilderConfig.model_validate({"remote": self.REMOTE | {"repository": "a/../b"}})

    def test_platforms_are_normalized_and_deduplicated_whatever_the_sequence(self) -> None:
        remote = RemoteConfig.model_validate(self.REMOTE | {"platforms": ("linux/x86_64", "linux/amd64")})
        assert remote.platforms == ["linux/amd64"]
        with pytest.raises(ValidationError, match="platforms"):
            RemoteConfig.model_validate(self.REMOTE | {"platforms": ("not-a-platform",)})

    def test_the_credential_secret_is_a_name_jobs_can_resolve(self) -> None:
        remote = RemoteConfig.model_validate(self.REMOTE | {"credential_secret": "system/builder-gcp"})
        assert remote.credential_secret == "system/builder-gcp"
        with pytest.raises(ValidationError, match="credential_secret"):
            RemoteConfig.model_validate(self.REMOTE | {"credential_secret": "a/b/c"})

    def test_the_build_timeout_is_positive(self) -> None:
        with pytest.raises(ValidationError, match="build_timeout_seconds"):
            BuilderConfig.model_validate({"remote": self.REMOTE | {"build_timeout_seconds": 0}})
