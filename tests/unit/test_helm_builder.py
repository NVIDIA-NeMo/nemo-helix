# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""The chart's builder: its build namespace, and the config and Jobs profiles it renders."""

import shutil
import subprocess
from pathlib import Path

import pytest
import yaml
from nemo_builder_plugin.config import BuilderConfig
from nemo_helix_plugin.jobs.execution_profiles import (
    RESERVED_JOB_ENVIRONMENT_VARIABLE_NAMES as PROFILE_RESERVED_ENV_NAMES,
)
from nemo_helix_plugin.jobs.execution_profiles import KubernetesJobExecutionProfile
from nhx.core.jobs.controllers.backends.base import (
    RESERVED_JOB_ENVIRONMENT_VARIABLE_NAMES,
    RESERVED_MANAGED_JOB_ENVIRONMENT_VARIABLE_PREFIXES,
)

ROOT = Path(__file__).parent.parent.parent
HELM_DIR = ROOT / "k8s" / "helm"
HELM_TEMPLATE_TIMEOUT_SECONDS = 60
BUILD_PROFILES = ["build-fetch", "build-control", "build-push"]
ENABLED = ("--set", "builder.enabled=true")


def _helm_template(*args: str, values: dict | None = None, chart: Path = HELM_DIR) -> list[dict]:
    if shutil.which("helm") is None:
        pytest.skip("helm is required to render the NeMo Helix chart")

    completed = subprocess.run(
        ["helm", "template", "nemo-helix", str(chart), "--namespace", "nhx", *args, "--values", "-"],
        input=yaml.safe_dump(values or {}),
        check=True,
        capture_output=True,
        text=True,
        timeout=HELM_TEMPLATE_TIMEOUT_SECONDS,
    )
    return [document for document in yaml.safe_load_all(completed.stdout) if document]


def _platform_config(documents: list[dict]) -> dict:
    config_map = next(
        document
        for document in documents
        if document["kind"] == "ConfigMap" and "config.yaml" in document.get("data", {})
    )
    return yaml.safe_load(config_map["data"]["config.yaml"])


def _profiles(config: dict) -> dict[str, KubernetesJobExecutionProfile]:
    """Every profile these tests render runs on kubernetes_job."""
    executors = config.get("jobs", {}).get("executors") or []
    profiles = [KubernetesJobExecutionProfile.model_validate(executor) for executor in executors]
    return {profile.profile: profile for profile in profiles}


def _in_namespace(documents: list[dict], namespace: str) -> dict[tuple[str, str], dict]:
    return {
        (document["kind"], document["metadata"]["name"]): document
        for document in documents
        if document["metadata"].get("namespace") == namespace
    }


def test_off_by_default() -> None:
    documents = _helm_template()
    config = _platform_config(documents)

    assert "builder" not in config
    assert not set(_profiles(config)) & set(BUILD_PROFILES)
    assert not any(document["kind"] == "Namespace" for document in documents)


def test_the_build_namespace_and_what_runs_there() -> None:
    documents = _helm_template(*ENABLED)

    namespace = next(document for document in documents if document["kind"] == "Namespace")
    assert namespace["metadata"]["name"] == "nhx-builds"
    assert namespace["metadata"]["labels"]["pod-security.kubernetes.io/enforce"] == "baseline"
    resources = _in_namespace(documents, "nhx-builds")
    assert {name for kind, name in resources if kind == "ServiceAccount"} == {
        "nhx-build-fetch",
        "nhx-build-control",
        "nhx-build-push",
    }
    assert resources["PersistentVolumeClaim", "nhx-build-work"]["spec"]["accessModes"] == ["ReadWriteMany"]
    assert ("LimitRange", "nhx-builds") in resources
    assert ("ResourceQuota", "nhx-builds") in resources
    # The jobs controller runs the build jobs there, with a Role of its own.
    binding = resources["RoleBinding", "nemo-helix-core-controller"]
    assert binding["subjects"] == [{"kind": "ServiceAccount", "name": "nemo-helix-core-controller", "namespace": "nhx"}]


def test_the_build_steps_profiles_and_config() -> None:
    config = _platform_config(_helm_template(*ENABLED))

    profiles = _profiles(config)
    for name in BUILD_PROFILES:
        profile = profiles[name]
        assert (profile.provider, profile.backend) == ("cpu", "kubernetes_job")
        assert profile.config.namespace == "nhx-builds"
        assert profile.config.service_account_name == name.replace("build-", "nhx-build-")
        assert profile.config.storage.pvc_name == "nhx-build-work"
        assert profile.config.cleanup_completed_jobs_immediately is True
        # A burst of builds queues each step behind the Jobs controller for longer than the 30-minute profile default.
        assert profile.config.ttl_seconds_before_active == 60 * 60
    # Build pods run in another namespace, so the platform's URL must name its own.
    assert config["platform"]["base_url"] == "http://nemo-helix-api.nhx.svc:8080"
    # Builder has nothing to set: the dev registry is off.
    assert "builder" not in config


def test_jobs_caps_the_builds_on_each_build_profile() -> None:
    profiles = _profiles(_platform_config(_helm_template(*ENABLED, "--set", "builder.maxConcurrentBuilds=5")))
    assert {name: profiles[name].config.max_active_jobs for name in BUILD_PROFILES} == dict.fromkeys(BUILD_PROFILES, 5)


def test_no_cap_leaves_the_build_profiles_at_the_jobs_default() -> None:
    values = {"builder": {"enabled": True, "maxConcurrentBuilds": None}}
    profiles = _profiles(_platform_config(_helm_template(values=values)))
    default = KubernetesJobExecutionProfile.model_validate({"profile": "x", "config": {}}).config.max_active_jobs
    assert {profiles[name].config.max_active_jobs for name in BUILD_PROFILES} == {default}


def test_step_config_reaches_every_build_profile() -> None:
    """The build-* profiles don't inherit executor_defaults, so builder.stepConfig gives them env and volumes."""
    volume = {"name": "ca", "secret": {"secret_name": "gateway-ca", "items": [{"key": "ca.crt", "path": "ca.crt"}]}}
    mount = {"name": "ca", "mount_path": "/etc/ca", "read_only": True}
    step_config = {
        "env": {"SSL_CERT_FILE": "/etc/ca/ca.crt"},
        "additionalVolumes": [volume],
        "additionalVolumeMounts": [mount],
    }
    profiles = _profiles(
        _platform_config(_helm_template(values={"builder": {"enabled": True, "stepConfig": step_config}}))
    )

    for name in BUILD_PROFILES:
        config = profiles[name].config
        assert config.env == {"SSL_CERT_FILE": "/etc/ca/ca.crt"}
        assert config.storage.pvc_name == "nhx-build-work"
        assert [v.model_dump(exclude_none=True) for v in config.storage.additional_volumes] == [volume]
        assert [m.model_dump(exclude_none=True) for m in config.storage.additional_volume_mounts] == [mount]


def test_step_env_values_render_as_strings() -> None:
    """Jobs takes only string env values; --set parses 2 as an int."""
    documents = _helm_template(*ENABLED, "--set", "builder.stepConfig.env.OMP_NUM_THREADS=2")
    profiles = _profiles(_platform_config(documents))
    assert {name: profiles[name].config.env for name in BUILD_PROFILES} == dict.fromkeys(
        BUILD_PROFILES, {"OMP_NUM_THREADS": "2"}
    )


def test_reserved_step_env_names_are_refused() -> None:
    """Jobs rejects a profile whose env takes a platform-reserved name, and with it every profile, so the chart refuses."""
    prefixed = [f"{prefix}X" for prefix in RESERVED_MANAGED_JOB_ENVIRONMENT_VARIABLE_PREFIXES]
    # Jobs loads its profiles through both the shared profile model and the server's, each with its own list.
    reserved = RESERVED_JOB_ENVIRONMENT_VARIABLE_NAMES | PROFILE_RESERVED_ENV_NAMES
    for name in [*sorted(reserved), *prefixed]:
        with pytest.raises(subprocess.CalledProcessError) as refused:
            _helm_template(*ENABLED, "--set", f"builder.stepConfig.env.{name}=x")
        assert "platform-reserved" in refused.value.stderr, name


def test_step_env_values_are_not_templates() -> None:
    """The chart runs its platform config through tpl; a step env value reaches Jobs as written."""
    value = "Summarize {{ text }} and }} {{"
    profiles = _profiles(
        _platform_config(
            _helm_template(values={"builder": {"enabled": True, "stepConfig": {"env": {"PROMPT": value}}}})
        )
    )
    assert {profiles[name].config.env["PROMPT"] for name in BUILD_PROFILES} == {value}


def test_step_volume_strings_are_not_templates() -> None:
    """Like env values, a volume or mount reaches Jobs as written, braces and all."""
    path = "/etc/{{ ca }}"
    step_config = {
        "additionalVolumes": [{"name": "ca", "secret": {"secret_name": "{{ ca }}"}}],
        "additionalVolumeMounts": [{"name": "ca", "mount_path": path, "sub_path": "{{ x }}"}],
    }
    profiles = _profiles(
        _platform_config(_helm_template(values={"builder": {"enabled": True, "stepConfig": step_config}}))
    )
    for name in BUILD_PROFILES:
        storage = profiles[name].config.storage
        assert storage.additional_volumes[0].secret.secret_name == "{{ ca }}"
        assert (storage.additional_volume_mounts[0].mount_path, storage.additional_volume_mounts[0].sub_path) == (
            path,
            "{{ x }}",
        )


def test_no_step_config_renders_the_build_profiles_without_it(tmp_path: Path) -> None:
    """helm upgrade --reuse-values keeps the old chart's defaults, which have no builder.stepConfig."""
    chart = tmp_path / "helm"
    shutil.copytree(HELM_DIR, chart)
    defaults = yaml.safe_load((chart / "values.yaml").read_text())
    del defaults["builder"]["stepConfig"]
    (chart / "values.yaml").write_text(yaml.safe_dump(defaults))

    for documents in (
        _helm_template(*ENABLED, "--set", "builder.stepConfig=null"),
        _helm_template(*ENABLED, chart=chart),
    ):
        profiles = _profiles(_platform_config(documents))
        for name in BUILD_PROFILES:
            assert profiles[name].config.env == {}
            assert profiles[name].config.storage.additional_volumes == []


def test_a_users_profiles_keep_the_builders() -> None:
    values = {
        "builder": {"enabled": True},
        "platformConfig": {
            "jobs": {
                "executors": [
                    {"provider": "cpu", "profile": "extra", "backend": "kubernetes_job", "config": {}},
                    {
                        "provider": "cpu",
                        "profile": "build-push",
                        "backend": "kubernetes_job",
                        "config": {"namespace": "elsewhere"},
                    },
                ]
            }
        },
    }
    config = _platform_config(_helm_template(values=values))

    profiles = _profiles(config)
    assert list(profiles) == ["extra", "build-push", "build-fetch", "build-control"]
    # The user's own build-push replaces the chart's.
    assert profiles["build-push"].config.namespace == "elsewhere"


def test_the_development_registry() -> None:
    documents = _helm_template(
        *ENABLED, "--set", "builder.devRegistry.enabled=true", "--set", "builder.devRegistry.password=test-only"
    )

    builder = BuilderConfig.model_validate(_platform_config(documents)["builder"])
    assert builder.registry == "nemo-helix-builder-registry.nhx.svc.cluster.local:5000"
    assert builder.registry_plain_http
    assert any(
        document["kind"] == "Deployment" and document["metadata"]["name"] == "nemo-helix-builder-registry"
        for document in documents
    )


def test_the_development_registry_needs_a_password() -> None:
    with pytest.raises(subprocess.CalledProcessError) as refused:
        _helm_template(*ENABLED, "--set", "builder.devRegistry.enabled=true")
    assert "builder.devRegistry.password is required" in refused.value.stderr


def test_network_policies_let_the_build_steps_reach_the_api() -> None:
    documents = _helm_template(
        *ENABLED,
        "--set",
        "networkPolicies.enabled=true",
        "--api-versions",
        "admissionregistration.k8s.io/v1/ValidatingAdmissionPolicy",
    )

    policy = next(
        document
        for document in documents
        if document["kind"] == "NetworkPolicy" and document["metadata"]["name"] == "nemo-helix-api-ingress"
    )
    sources = [peer for rule in policy["spec"]["ingress"] for peer in rule["from"]]
    assert {
        "namespaceSelector": {"matchLabels": {"kubernetes.io/metadata.name": "nhx-builds"}},
        "podSelector": {"matchLabels": {"app": "nemo-job", "nhx.nvidia.com/managed_by": "jobs-controller"}},
    } in sources


def test_the_build_namespace_takes_extra_labels_but_keeps_its_pod_security() -> None:
    labels = {"nvcr-imagepull": "enabled", "pod-security.kubernetes.io/enforce": "privileged"}
    documents = _helm_template(values={"builder": {"enabled": True, "namespaceLabels": labels}})

    namespace = next(document for document in documents if document["kind"] == "Namespace")
    assert namespace["metadata"]["labels"]["nvcr-imagepull"] == "enabled"
    assert namespace["metadata"]["labels"]["pod-security.kubernetes.io/enforce"] == "baseline"


def test_the_jobs_controllers_role_carries_its_component_label() -> None:
    documents = _helm_template(*ENABLED, "--set", "core.controller.componentLabel=custom-controller")

    role = _in_namespace(documents, "nhx-builds")["Role", "nemo-helix-core-controller"]
    assert role["metadata"]["labels"]["app.kubernetes.io/component"] == "custom-controller"


class TestWithOpenSandboxOnTheCluster:
    """Jobs gives every job pod a required reference to the OpenSandbox key, which no build step uses."""

    def test_the_build_namespace_gets_a_placeholder_not_the_key(self) -> None:
        documents = _helm_template(*ENABLED, "--set", "sandboxClusterCapable=true")

        secret = _in_namespace(documents, "nhx-builds")["Secret", "opensandbox-server-api-key"]
        assert secret["stringData"] == {"api-key": "not-the-opensandbox-key"}

    def test_under_the_name_and_key_the_platform_config_gives(self) -> None:
        platform = {
            "sandbox_cluster_capable": True,
            "sandbox_api_key_secret": "os-key",
            "sandbox_api_key_secret_key": "k",
        }
        documents = _helm_template(values={"builder": {"enabled": True}, "platformConfig": {"platform": platform}})

        secret = _in_namespace(documents, "nhx-builds")["Secret", "os-key"]
        assert list(secret["stringData"]) == ["k"]

    def test_none_without_it(self) -> None:
        documents = _helm_template(*ENABLED)
        assert not [kind for kind, _ in _in_namespace(documents, "nhx-builds") if kind == "Secret"]


@pytest.mark.parametrize(
    ("args", "refusal"),
    [
        pytest.param(("--set", "builder.namespace=nhx"), "must not be the release namespace", id="release-namespace"),
        pytest.param(
            ("--set", "builder.limitRange.enabled=false"), "builder.resourceQuota needs builder.limitRange", id="quota"
        ),
        # Without builder-settle, an image whose job ended stays pending in listings.
        pytest.param(
            ("--set", "core.controller.controllers={jobs}"),
            "needs the builder-settle controller",
            id="controllers-without-settle",
        ),
        pytest.param(
            ("--set", "core.controller.controllerGroup=core"),
            "needs the builder-settle controller",
            id="a-group-without-settle",
        ),
        # Jobs takes its own spelling; Helm's would render, then fail every profile when Jobs loads its config.
        pytest.param(
            (
                "--set",
                "builder.stepConfig.additionalVolumeMounts[0].name=ca",
                "--set",
                "builder.stepConfig.additionalVolumeMounts[0].mountPath=/etc/ca",
            ),
            "needs name and mount_path",
            id="step-mount-in-helm-spelling",
        ),
        pytest.param(
            (
                "--set",
                "builder.stepConfig.additionalVolumes[0].name=ca",
                "--set",
                "builder.stepConfig.additionalVolumes[0].secret.secretName=gateway-ca",
            ),
            "needs secret_name",
            id="step-secret-volume-in-helm-spelling",
        ),
        pytest.param(
            (
                "--set",
                "builder.stepConfig.additionalVolumeMounts[0].name=ca",
                "--set",
                "builder.stepConfig.additionalVolumeMounts[0].mount_path=/etc/ca",
                "--set",
                "builder.stepConfig.additionalVolumeMounts[0].readOnly=true",
            ),
            "Helm's spelling",
            id="step-mount-read-only",
        ),
        pytest.param(
            (
                "--set",
                "builder.stepConfig.additionalVolumes[0].name=ca",
                "--set",
                "builder.stepConfig.additionalVolumes[0].configMap.name=ca",
            ),
            "Helm's spelling",
            id="step-config-map-volume",
        ),
        pytest.param(
            (
                "--set",
                "builder.stepConfig.additionalVolumes[0].name=ca",
                "--set",
                "builder.stepConfig.additionalVolumes[0].secret.secret_name=gateway-ca",
                "--set",
                "builder.stepConfig.additionalVolumes[0].secret.defaultMode=256",
            ),
            "Helm's spelling",
            id="step-secret-default-mode",
        ),
        # Jobs takes exactly one source per volume, with that source's required key.
        pytest.param(
            ("--set-json", 'builder.stepConfig.additionalVolumes=[{"name":"ca"}]'),
            "needs exactly one of",
            id="step-volume-without-a-source",
        ),
        pytest.param(
            (
                "--set-json",
                'builder.stepConfig.additionalVolumes=[{"name":"ca","empty_dir":{},"secret":{"secret_name":"s"}}]',
            ),
            "needs exactly one of",
            id="step-volume-with-two-sources",
        ),
        pytest.param(
            ("--set-json", 'builder.stepConfig.additionalVolumes=[{"name":"ca","config_map":{}}]'),
            "config_map needs name",
            id="step-config-map-volume-without-a-name",
        ),
    ],
)
def test_what_the_chart_refuses(args: tuple[str, ...], refusal: str) -> None:
    with pytest.raises(subprocess.CalledProcessError) as refused:
        _helm_template(*ENABLED, *args)
    assert refusal in refused.value.stderr


@pytest.mark.parametrize(
    "extra_args",
    [
        pytest.param(["--controllers=jobs"], id="controllers"),
        pytest.param(["--controllers", "jobs"], id="controllers-as-two-args"),
        pytest.param(["--controller-group=core"], id="group"),
    ],
)
def test_a_selection_in_extra_args_without_settle_is_refused_too(extra_args: list[str]) -> None:
    """It replaces core.controller's own selection, so the chart reads it instead."""
    with pytest.raises(subprocess.CalledProcessError) as refused:
        _helm_template(values={"builder": {"enabled": True}, "core": {"controller": {"extraArgs": extra_args}}})
    assert "needs the builder-settle controller" in refused.value.stderr


@pytest.mark.parametrize(
    "controller",
    [
        pytest.param({"controllers": ["jobs", "builder-settle"]}, id="controllers"),
        pytest.param({"extraArgs": ["--controllers=jobs,builder-settle"]}, id="extra-args"),
        pytest.param({"extraArgs": ["--controllers", "jobs, builder-settle"]}, id="extra-args-as-two-args"),
        pytest.param({"extraArgs": ["--controller-group=all"]}, id="extra-args-group"),
        # Deprecated: 0.10's name for builder-settle, which it runs.
        pytest.param({"controllers": ["jobs", "builder-queue"]}, id="deprecated-name"),
    ],
)
def test_a_selection_with_settle_renders(controller: dict) -> None:
    documents = _helm_template(values={"builder": {"enabled": True}, "core": {"controller": controller}})
    assert any(document.get("kind") == "Namespace" for document in documents)
