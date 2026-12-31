# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""The frozen sandbox policy and the resolver that copies an operator profile into it."""

import json

import pytest
from harbor.models.task.config import TaskConfig
from nemo_evals.config import EvaluatorConfig, HarborTaskJobsConfig
from nemo_evals.harbor.remote.profile import (
    ResolvedHarborSandboxPolicy,
    ResourceOverrides,
    SandboxSelection,
    resource_defaults,
)
from nemo_evals.harbor.remote.resources import defaulted_resources_notice, task_sandboxes
from nemo_evals.harbor.remote.sandbox_policy import SandboxPolicyError, resolve_sandbox_policy, task_resources_violation
from nemo_helix_plugin.config import Configuration
from pydantic import ValidationError


def test_policy_round_trips_and_is_frozen(sandbox_policy):
    assert ResolvedHarborSandboxPolicy.model_validate_json(sandbox_policy.model_dump_json()) == sandbox_policy
    with pytest.raises(ValidationError, match="frozen"):
        sandbox_policy.profile = "other"


@pytest.mark.parametrize(
    ("update", "match"),
    [
        ({"resource_classes": {"cpu": {"template": "harbor-cpu", "dispatcher_profile": "k8s-cpu"}}}, "Extra inputs"),
        ({"root_template": "harbor-cpu-root"}, "Extra inputs"),
        ({"max_sandbox_lifetime_s": 0}, "greater than or equal to 1"),
        ({"surprise": True}, "Extra inputs"),
    ],
)
def test_policy_rejects_invalid_fields(sandbox_policy, update, match):
    with pytest.raises(ValidationError, match=match):
        ResolvedHarborSandboxPolicy.model_validate(sandbox_policy.model_dump() | update)


def test_resource_defaults_are_capped_by_the_ceilings(sandbox_policy):
    assert resource_defaults(sandbox_policy.model_copy(update={"max_cpus": None, "max_memory_mb": None})) == {
        "cpus": 1,
        "memory_mb": 2048,
    }
    capped = sandbox_policy.model_copy(update={"max_cpus": 8, "max_memory_mb": 1024})
    assert resource_defaults(capped) == {"cpus": 1, "memory_mb": 1024}


SIZED = {"cpus": 2, "memory_mb": 4096}


@pytest.mark.parametrize(
    ("config", "overrides", "ceilings", "violation"),
    [
        ({"environment": {**SIZED, "cpus": 16}}, {}, {"max_cpus": 8}, "agent sandbox cpus=16 (task.toml)"),
        ({"environment": {**SIZED, "cpus": 8}}, {}, {"max_cpus": 8}, None),
        ({"environment": {**SIZED, "cpus": 16}}, {"cpus": 4}, {"max_cpus": 8}, None),
        ({"environment": SIZED}, {"cpus": 16}, {}, None),  # an override over the ceiling never gets this far
        (
            {"environment": SIZED, "verifier": {"environment_mode": "separate", "environment": {"memory_mb": 9000}}},
            {},
            {"max_memory_mb": 8192},
            "verifier sandbox memory_mb=9000 (task.toml)",
        ),
        (
            {"environment": {**SIZED, "memory_mb": 9000}, "verifier": {}},
            {"memory_mb": 4096},
            {"max_memory_mb": 8192},
            None,
        ),
        ({"environment": {}}, {}, {"max_cpus": 1, "max_memory_mb": 1024}, None),  # the defaults are capped
        ({"environment": {**SIZED, "storage_mb": 50_000}}, {}, {"max_storage_mb": 40_000}, "agent sandbox storage_mb"),
        ({"environment": {**SIZED, "storage_mb": 50_000}}, {}, {"max_disk_mb": 40_000}, None),  # clamped, not refused
        ({"environment": {"cpus": 64, "memory_mb": 1_000_000}}, {}, {}, None),
    ],
)
def test_task_resources_violation(sandbox_policy, config, overrides, ceilings, violation):
    policy = sandbox_policy.model_copy(
        update={
            "max_cpus": None,
            "max_memory_mb": None,
            "max_storage_mb": None,
            **ceilings,
            "resource_overrides": ResourceOverrides(**overrides),
        }
    )
    found = task_resources_violation(TaskConfig.model_validate(config), policy)
    if violation is None:
        assert found is None
    else:
        assert found is not None and found.startswith(violation) and policy.profile in found


@pytest.mark.parametrize("enforce_disk_limit", [True, False])
def test_a_storage_only_task_gets_default_cpu_and_memory(sandbox_policy, enforce_disk_limit):
    policy = sandbox_policy.model_copy(update={"enforce_disk_limit": enforce_disk_limit, "max_memory_mb": 1024})
    config = TaskConfig.model_validate(
        {"environment": {"storage_mb": 4096}, "verifier": {"environment_mode": "separate"}}
    )
    for sandbox in task_sandboxes(config, policy):
        assert (sandbox.config.cpus, sandbox.config.memory_mb, sandbox.config.storage_mb) == (1, 1024, 4096)
        assert sandbox.defaulted == ("cpus", "memory_mb")
    assert config.environment.cpus is None  # never changed in place


def test_defaulted_resources_notice_names_each_sandbox(sandbox_policy):
    policy = sandbox_policy.model_copy(update={"max_cpus": None, "max_memory_mb": 1024})
    tasks = [
        ("hello/a", {"environment": {"cpus": 2}}),
        ("hello/b", {"environment": SIZED, "verifier": {"environment_mode": "separate", "environment": {}}}),
        ("hello/c", {"environment": SIZED}),
    ]
    assert defaulted_resources_notice(tasks, policy) == (
        "2 tasks rely on default sandbox resources: hello/a agent memory_mb=1024, "
        "hello/b verifier cpus=1 memory_mb=1024. Set them in task.toml or pass --cpus/--memory-mb."
    )
    assert defaulted_resources_notice(tasks[2:], policy) is None


def test_omitted_selection_freezes_the_default_profile(harbor_config, sandbox_platform):
    for selection in (None, SandboxSelection(), SandboxSelection(cpus=2)):
        policy = resolve_sandbox_policy(harbor_config, sandbox_platform, selection)
        assert policy.profile == harbor_config.default_sandbox_profile == "harbor-standard"
    config = harbor_config.model_copy(update={"default_sandbox_profile": "harbor-open"})
    assert resolve_sandbox_policy(config, sandbox_platform).profile == "harbor-open"


def test_selected_profile_name_is_not_an_override(harbor_config, sandbox_platform):
    policy = resolve_sandbox_policy(harbor_config, sandbox_platform, SandboxSelection(profile="harbor-open", cpus=2))
    assert policy.resource_overrides == ResourceOverrides(cpus=2)


def test_resolver_freezes_named_profile_and_platform_server(harbor_config, sandbox_platform):
    policy = resolve_sandbox_policy(harbor_config, sandbox_platform, SandboxSelection(profile="harbor-open"))
    assert policy.profile == "harbor-open"
    assert policy.egress_allow == ("igw.svc.cluster.local", "inference-api.nvidia.com")
    assert policy.backend is None and policy.connection is not None
    assert policy.connection.domain == sandbox_platform.sandbox_server_domain
    assert policy.connection.protocol == "http" and policy.connection.use_server_proxy is True
    assert policy.max_sandbox_lifetime_s == 30_600


def test_resolver_freezes_agent_channel_default_empty(harbor_config, sandbox_platform):
    assert resolve_sandbox_policy(harbor_config, sandbox_platform).agent_channel == ()
    data = harbor_config.model_dump()
    data["sandbox_profiles"]["harbor-standard"]["agent_channel"] = ["igw.svc.cluster.local"]
    config = HarborTaskJobsConfig.model_validate(data)
    policy = resolve_sandbox_policy(config, sandbox_platform)
    assert policy.agent_channel == ("igw.svc.cluster.local",)


def test_resolver_rejects_unknown_profile_listing_names(harbor_config, sandbox_platform):
    with pytest.raises(
        SandboxPolicyError, match="unknown execution.sandbox.profile 'strict'.*harbor-open, harbor-standard"
    ):
        resolve_sandbox_policy(harbor_config, sandbox_platform, SandboxSelection(profile="strict"))


@pytest.mark.parametrize("update", [{"sandbox_cluster_capable": False}, {"sandbox_server_domain": None}])
def test_resolver_requires_platform_opensandbox(harbor_config, sandbox_platform, update):
    with pytest.raises(SandboxPolicyError, match="OpenSandbox isn't configured"):
        resolve_sandbox_policy(harbor_config, sandbox_platform.model_copy(update=update))


def test_operator_config_requires_digest_pinned_dispatcher_image(harbor_config):
    data = harbor_config.model_dump()
    data["dispatcher_image"] = "registry.invalid/nhx-tasks:latest"
    with pytest.raises(ValidationError, match="dispatcher_image"):
        HarborTaskJobsConfig.model_validate(data)


def test_operator_config_may_omit_dispatcher_image(harbor_config):
    data = harbor_config.model_dump()
    del data["dispatcher_image"]
    assert HarborTaskJobsConfig.model_validate(data).dispatcher_image is None


def test_operator_config_may_omit_dispatcher_profiles(harbor_config):
    data = harbor_config.model_dump()
    del data["dispatcher_profiles"]
    assert HarborTaskJobsConfig.model_validate(data).dispatcher_profiles == ("default",)


def test_operator_config_rejects_empty_dispatcher_profiles(harbor_config):
    data = harbor_config.model_dump()
    data["dispatcher_profiles"] = []
    with pytest.raises(ValidationError, match="dispatcher_profiles"):
        HarborTaskJobsConfig.model_validate(data)


def test_operator_config_requires_the_default_profile(harbor_config):
    data = harbor_config.model_dump()
    data["default_sandbox_profile"] = "harbor-gpu"
    with pytest.raises(ValidationError, match="default_sandbox_profile 'harbor-gpu' isn't a sandbox_profiles key"):
        HarborTaskJobsConfig.model_validate(data)


@pytest.mark.parametrize(
    "removed",
    [
        {"resource_classes": {"cpu": {"template": "harbor-cpu", "dispatcher_profile": "k8s-cpu"}}},
        {"root_template": "x"},
    ],
)
def test_operator_config_rejects_removed_template_fields(harbor_config, removed):
    """A deployment config still setting them fails at startup rather than seeming to select a template."""
    data = harbor_config.model_dump()
    data["sandbox_profiles"]["harbor-standard"].update(removed)
    with pytest.raises(ValidationError, match="Extra inputs"):
        HarborTaskJobsConfig.model_validate(data)


def with_profile(harbor_config: HarborTaskJobsConfig, **settings: object) -> HarborTaskJobsConfig:
    data = harbor_config.model_dump()
    data["sandbox_profiles"]["harbor-standard"].update(settings)
    return HarborTaskJobsConfig.model_validate(data)


def test_resolver_freezes_request_overrides(harbor_config, sandbox_platform):
    overrides = ResourceOverrides(cpus=4, memory_mb=8192)
    policy = resolve_sandbox_policy(harbor_config, sandbox_platform, SandboxSelection(**overrides.model_dump()))
    assert policy.resource_overrides == overrides
    assert resolve_sandbox_policy(harbor_config, sandbox_platform).resource_overrides == (ResourceOverrides())


def test_resolver_freezes_ceilings_and_disk_limit(harbor_config, sandbox_platform):
    default = resolve_sandbox_policy(harbor_config, sandbox_platform)
    assert (default.max_cpus, default.max_memory_mb, default.max_storage_mb) == (None, None, None)
    assert default.enforce_disk_limit is True and default.max_disk_mb == 131_072
    config = with_profile(harbor_config, max_cpus=8, max_memory_mb=16_384, enforce_disk_limit=False, max_disk_mb=None)
    policy = resolve_sandbox_policy(config, sandbox_platform)
    assert (policy.max_cpus, policy.max_memory_mb) == (8, 16_384)
    assert policy.enforce_disk_limit is False and policy.max_disk_mb is None


@pytest.mark.parametrize(
    ("field", "ceiling"), [("cpus", "max_cpus"), ("memory_mb", "max_memory_mb"), ("storage_mb", "max_storage_mb")]
)
def test_resolver_rejects_overrides_over_the_profile_ceiling(harbor_config, sandbox_platform, field, ceiling):
    config = with_profile(harbor_config, **{ceiling: 1000})
    at_ceiling = resolve_sandbox_policy(config, sandbox_platform, SandboxSelection.model_validate({field: 1000}))
    assert getattr(at_ceiling.resource_overrides, field) == 1000
    with pytest.raises(SandboxPolicyError, match=rf"execution.sandbox.{field}=1001 exceeds .*'s {ceiling}=1000"):
        resolve_sandbox_policy(config, sandbox_platform, SandboxSelection.model_validate({field: 1001}))


def test_resolver_without_a_ceiling_accepts_any_override(harbor_config, sandbox_platform):
    overrides = ResourceOverrides(cpus=512, memory_mb=1_048_576)
    assert resolve_sandbox_policy(
        harbor_config, sandbox_platform, SandboxSelection(**overrides.model_dump())
    ).resource_overrides == (overrides)


def test_resolver_caps_storage_at_the_disk_limit(harbor_config, sandbox_platform):
    resolve_sandbox_policy(harbor_config, sandbox_platform, SandboxSelection(storage_mb=131_072))
    with pytest.raises(SandboxPolicyError, match="storage_mb=131073 exceeds .*'s max_disk_mb=131072"):
        resolve_sandbox_policy(harbor_config, sandbox_platform, SandboxSelection(storage_mb=131_073))
    unenforced = with_profile(harbor_config, enforce_disk_limit=False)
    resolve_sandbox_policy(unenforced, sandbox_platform, SandboxSelection(storage_mb=262_144))


def test_resolver_freezes_a_profile_that_turns_the_egress_check_off(harbor_config, sandbox_platform):
    """Off is the operator's choice on a profile: it reaches the run's frozen policy and survives the round trip."""
    assert resolve_sandbox_policy(harbor_config, sandbox_platform).egress_verification == "strict"
    policy = resolve_sandbox_policy(with_profile(harbor_config, egress_verification="off"), sandbox_platform)
    assert policy.egress_verification == "off"
    assert ResolvedHarborSandboxPolicy.model_validate_json(policy.model_dump_json()) == policy
    with pytest.raises(ValidationError):
        with_profile(harbor_config, egress_verification="none")


BACKEND_PROFILE = {
    "backend": "test-backend",
    "backend_options": {"project": "evals", "auth": {"token_file": "/etc/sandbox/token"}},
    "egress_allow": ["igw.svc.cluster.local"],
}


def on_backend(**settings: object) -> HarborTaskJobsConfig:
    """A deployment whose default profile runs on a registered sandbox backend."""
    return HarborTaskJobsConfig.model_validate(
        {
            "default_sandbox_profile": "on-backend",
            "sandbox_profiles": {"on-backend": BACKEND_PROFILE | settings, "harbor-standard": {}},
        }
    )


def test_a_backend_profile_freezes_its_backend_and_needs_no_opensandbox_server(sandbox_platform):
    """A backend profile resolves on a platform with no OpenSandbox server, and its plan names no OpenSandbox check."""
    platform = sandbox_platform.model_copy(update={"sandbox_cluster_capable": False, "sandbox_server_domain": None})

    policy = resolve_sandbox_policy(on_backend(), platform)

    assert (policy.backend, policy.backend_options, policy.connection) == (
        "test-backend",
        BACKEND_PROFILE["backend_options"],
        None,
    )
    assert policy.egress_allow == ("igw.svc.cluster.local",)
    assert policy.egress_verification is None  # the backend applies the rules, and nothing reads them back
    assert ResolvedHarborSandboxPolicy.model_validate_json(policy.model_dump_json()) == policy


def test_a_profile_without_a_backend_still_runs_on_opensandbox(sandbox_platform):
    """A profile with no backend still resolves to the platform's OpenSandbox server."""
    policy = resolve_sandbox_policy(on_backend(), sandbox_platform, SandboxSelection(profile="harbor-standard"))
    assert policy.backend is None and policy.backend_options == {}
    assert policy.connection is not None and policy.connection.domain == sandbox_platform.sandbox_server_domain


def test_a_plan_frozen_before_backends_still_loads(sandbox_policy):
    """A plan saved before backend settings existed loads unchanged."""
    earlier = sandbox_policy.model_dump(mode="json", exclude={"backend", "backend_options", "platform_egress"})
    assert ResolvedHarborSandboxPolicy.model_validate(earlier) == sandbox_policy


def test_an_opensandbox_plan_reads_as_it_did_before_backends(sandbox_policy):
    """A task Job on an older dispatcher image refuses keys it doesn't know, so they're left out at their defaults."""
    dumped = sandbox_policy.model_dump(mode="json")
    assert not {"backend", "backend_options", "platform_egress"} & dumped.keys()
    assert dumped["egress_verification"] == sandbox_policy.egress_verification


def test_a_backend_plan_keeps_its_backend_settings(sandbox_platform):
    """A backend run's plan keeps its backend settings through a save and load."""
    policy = resolve_sandbox_policy(on_backend(platform_egress=True, egress_allow=[]), sandbox_platform)
    dumped = policy.model_dump(mode="json")
    assert (dumped["backend"], dumped["platform_egress"]) == ("test-backend", True)
    assert "connection" not in dumped or dumped["connection"] is None
    assert ResolvedHarborSandboxPolicy.model_validate(dumped) == policy


@pytest.mark.parametrize(
    "update",
    [
        {"backend": "test-backend"},  # both an OpenSandbox server and a backend
        {"connection": None},  # neither
        {"backend_options": {"project": "evals"}},  # options without a backend
        {"platform_egress": True},  # the platform's network rules without a backend
        {"connection": None, "backend": "test-backend"},  # a backend with OpenSandbox's egress check
        {"egress_verification": None},  # an OpenSandbox connection without it
    ],
    ids=["both", "neither", "options", "platform-egress", "backend-egress-check", "no-egress-check"],
)
def test_a_policy_names_one_place_to_run(sandbox_policy, update):
    """A plan must name exactly one place to run, with only that place's settings."""
    with pytest.raises(ValidationError):
        ResolvedHarborSandboxPolicy.model_validate(sandbox_policy.model_dump() | update)


@pytest.mark.parametrize(
    "setting",
    [
        {"connection": {"request_timeout_s": 30}},
        {"egress_verification": "off"},
        {"agent_setup_egress": ["registry.npmjs.org"]},
        {"gpu_types": ["A100"]},
    ],
)
def test_a_backend_profile_refuses_settings_only_opensandbox_reads(setting):
    """Each OpenSandbox-only setting is refused on a backend profile, rather than silently ignored."""
    (name,) = setting
    with pytest.raises(ValidationError, match=rf"{name} only apply to OpenSandbox"):
        on_backend(**setting)


@pytest.mark.parametrize(
    ("options", "named"),
    [
        ({"api_key": "sk-123"}, "api_key"),
        ({"auth": {"token": "abc"}}, "auth.token"),
        ({"password": "hunter2", "project": "evals"}, "password"),
        ({"token_file": "an-opaque-bearer-value-0123456789"}, "token_file"),  # a token where its file belongs
    ],
)
def test_backend_options_name_credentials_by_their_files(options, named):
    """Backend options that hold a credential, rather than its file's path, fail when the deployment starts."""
    with pytest.raises(ValidationError, match=rf"backend_options {named} look like credentials"):
        on_backend(backend_options=options)


def test_a_refused_credential_is_not_quoted_in_the_error():
    """Pydantic quotes the input by default, which would log the very credential the check refuses."""
    settings = {
        "harbor": {"sandbox_profiles": {"harbor-standard": {"backend": "b", "backend_options": {"api_key": "sk-123"}}}}
    }
    with pytest.raises(ValidationError, match="look like credentials") as refused:
        EvaluatorConfig(runs=settings)
    assert "sk-123" not in str(refused.value)


def test_a_backend_profile_from_the_environment_loads_beside_a_yaml_evals_section(monkeypatch):
    """The platform's loader dumps the environment's settings and validates them again under the YAML's, which sets
    every field; the OpenSandbox defaults that dump writes out aren't settings the profile chose."""
    runs = {"harbor": {"default_sandbox_profile": "on-backend", "sandbox_profiles": {"on-backend": BACKEND_PROFILE}}}
    monkeypatch.setenv("NEMO_EVALS_RUNS", json.dumps(runs))

    config = Configuration.global_settings_to_service_config({"evals": {"container_image_ref": "x"}}, EvaluatorConfig)

    assert config.runs.harbor is not None
    assert config.runs.harbor.sandbox_profiles["on-backend"].backend == "test-backend"


def test_backend_options_need_a_backend():
    """Backend options on an OpenSandbox profile would be ignored, so they're refused."""
    with pytest.raises(ValidationError, match="backend_options and platform_egress need a backend"):
        HarborTaskJobsConfig.model_validate({"sandbox_profiles": {"harbor-standard": {"backend_options": {"a": 1}}}})


def test_a_platform_egress_profile_freezes_it_and_lists_no_hosts(sandbox_platform):
    """A platform_egress profile's plan records it and carries no hosts of its own."""
    config = on_backend(platform_egress=True, egress_allow=[])
    policy = resolve_sandbox_policy(config, sandbox_platform)
    assert policy.platform_egress is True and policy.egress_allow == ()


@pytest.mark.parametrize("hosts", [{"egress_allow": ["igw.svc.cluster.local"]}, {"agent_channel": ["igw.svc"]}])
def test_platform_egress_refuses_hosts_nothing_would_apply(hosts):
    """Under the platform's rules the profile's own hosts would never apply, so listing any is refused."""
    with pytest.raises(ValidationError, match="can't also list egress_allow or agent_channel"):
        on_backend(platform_egress=True, **({"egress_allow": []} | hosts))


def test_platform_egress_needs_a_backend():
    """platform_egress on an OpenSandbox profile would be ignored, so it's refused."""
    with pytest.raises(ValidationError, match="platform_egress need a backend"):
        HarborTaskJobsConfig.model_validate({"sandbox_profiles": {"harbor-standard": {"platform_egress": True}}})


def test_request_egress_is_frozen_apart_from_the_profile_hosts(harbor_config, sandbox_platform):
    policy = resolve_sandbox_policy(
        harbor_config,
        sandbox_platform,
        SandboxSelection(egress_allow=("api.openai.com", "*.example.org", "10.0.0.0/8")),
    )
    assert policy.request_egress_allow == ("api.openai.com", "*.example.org", "10.0.0.0/8")
    assert policy.egress_allow == resolve_sandbox_policy(harbor_config, sandbox_platform).egress_allow


@pytest.mark.parametrize(
    "host",
    ["https://api.openai.com", "api.openai.com:443", "api.openai.com/v1", "", "a b", "*", "*.", "foo*bar", "**.com"],
)
def test_request_egress_entries_take_only_hosts_wildcards_ips_and_cidrs(host):
    with pytest.raises(ValidationError, match="must be a hostname"):
        SandboxSelection(egress_allow=(host,))


@pytest.mark.parametrize("host", ["0.0.0.0/0", "::/0"])
def test_request_egress_refuses_a_range_that_allows_everything(host):
    with pytest.raises(ValidationError, match="every destination"):
        SandboxSelection(egress_allow=(host,))


def test_request_egress_is_written_canonically_and_deduplicated():
    selection = SandboxSelection(egress_allow=("API.OpenAI.com.", "api.openai.com", "10.1.2.3/8", "::1"))
    assert selection.egress_allow == ("api.openai.com", "10.0.0.0/8", "::1")


def test_request_egress_is_refused_on_a_profile_under_platform_network_rules(sandbox_platform):
    config = on_backend(platform_egress=True, egress_allow=[])
    with pytest.raises(SandboxPolicyError, match="egress_allow can't apply.*platform_egress"):
        resolve_sandbox_policy(config, sandbox_platform, SandboxSelection(egress_allow=("api.openai.com",)))


def test_request_lifetimes_may_only_lower_the_profile_values(harbor_config, sandbox_platform):
    operator = resolve_sandbox_policy(harbor_config, sandbox_platform)
    lowered = resolve_sandbox_policy(
        harbor_config, sandbox_platform, SandboxSelection(max_sandbox_lifetime_s=7200, unschedulable_after_s=60)
    )
    assert (lowered.max_sandbox_lifetime_s, lowered.unschedulable_after_s) == (7200, 60)
    assert operator.max_sandbox_lifetime_s > 7200
    for field, value in (
        ("max_sandbox_lifetime_s", operator.max_sandbox_lifetime_s + 1),
        ("unschedulable_after_s", operator.unschedulable_after_s + 1),
    ):
        with pytest.raises(SandboxPolicyError, match=f"execution.sandbox.{field}={value} exceeds"):
            resolve_sandbox_policy(harbor_config, sandbox_platform, SandboxSelection.model_validate({field: value}))


def test_a_request_lifetime_must_leave_room_for_scoring(harbor_config, sandbox_platform):
    reserve = harbor_config.sandbox_profiles["harbor-standard"].scoring_reserve_s
    resolve_sandbox_policy(harbor_config, sandbox_platform, SandboxSelection(max_sandbox_lifetime_s=reserve + 1))
    with pytest.raises(SandboxPolicyError, match="leaves no time before.*scoring_reserve_s"):
        resolve_sandbox_policy(harbor_config, sandbox_platform, SandboxSelection(max_sandbox_lifetime_s=reserve))


def test_unset_overrides_stay_out_of_the_request_body():
    """An older client's request keeps its digest: only a field it set appears."""
    assert SandboxSelection(cpus=4).model_dump(mode="json") == {
        "profile": None,
        "cpus": 4,
        "memory_mb": None,
        "storage_mb": None,
    }
    assert SandboxSelection(max_sandbox_lifetime_s=7200, egress_allow=("a.com",)).model_dump(
        mode="json", exclude_none=True
    ) == {
        "egress_allow": ["a.com"],
        "max_sandbox_lifetime_s": 7200,
    }
