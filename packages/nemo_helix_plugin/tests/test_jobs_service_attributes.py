# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""A job type's ``service_attributes`` on the job create route: what the Jobs create request carries, and who sends it."""

from __future__ import annotations

from collections.abc import Callable
from contextlib import asynccontextmanager
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import FastAPI, HTTPException, status
from nemo_helix_plugin.auth import AuthContext
from nemo_helix_plugin.dependencies import get_entity_client, get_nemo_client, get_submission_authorizer
from nemo_helix_plugin.job import NemoJob
from nemo_helix_plugin.jobs.api_factory import (
    ContainerSpec,
    GPUExecutionProviderSpec,
    HelixJobEnvironmentVariable,
    HelixJobSecretEnvironmentVariableRef,
    HelixJobSpec,
    HelixJobStep,
    JobRouteOption,
    ServiceAttributesProvider,
    job_route_factory,
)
from nemo_helix_plugin.jobs.lifecycle import JOB_SUBMISSION_METADATA_KEY, JobSubmissionMetadata
from nemo_helix_plugin.jobs.routes import add_job_routes
from nemo_helix_plugin.jobs.types import StoredJobSpec
from nemo_helix_plugin.openshell.types import GatewayProviderBinding
from pydantic import BaseModel
from starlette.testclient import TestClient

_CREATE_URL = "/apis/widgets/v2/workspaces/team%2Fa/jobs"
_FACTORY = "nemo_helix_plugin.jobs.api_factory"
_GRANT = {"widget_grant": {"kind": "x"}}
_CREATE_JOBS = ("POST", "/apis/jobs/v2/workspaces/team%2Fa/jobs")
_CREATE_FILESETS = ("POST", "/apis/files/v2/workspaces/team%2Fa/filesets")


class _Spec(BaseModel):
    label: str


def _compile(workspace: str, input_spec: _Spec, spec: _Spec, *args: object) -> HelixJobSpec:
    del workspace, input_spec, args
    executor = GPUExecutionProviderSpec(provider="gpu", profile="default", container=ContainerSpec(image="w:1"))
    return HelixJobSpec(steps=[HelixJobStep(name="work", executor=executor, config={"label": spec.label})])


def _compile_with_references(workspace: str, input_spec: _Spec, spec: _Spec, *args: object) -> HelixJobSpec:
    """A job that reads a secret into its environment, and a gateway credential and an input fileset."""
    platform_spec = _compile(workspace, input_spec, spec, *args)
    step = platform_spec.steps[0]
    step.environment = [
        HelixJobEnvironmentVariable(name="PLAIN", value="1"),
        HelixJobEnvironmentVariable(name="API_KEY", from_secret=HelixJobSecretEnvironmentVariableRef(name="api-key")),
    ]
    step.gateway_providers = {"llm": GatewayProviderBinding(profile="nim", credentials={"token": "shared/nim-key"})}
    step.gateway_read_filesets = ["shared/inputs"]
    return platform_spec


def _grant(spec: _Spec, workspace: str, job_name: str | None) -> dict[str, Any]:
    del workspace, job_name
    return {"widget_grant": {"kind": spec.label}}


class _WidgetJob(NemoJob):
    name = "widget"
    spec_schema = _Spec
    job_collection_path = "/jobs"

    def run(self, *args: Any, **kwargs: Any) -> dict[str, Any]:
        return {}

    @classmethod
    async def compile(cls, *, spec: BaseModel, **kwargs: Any) -> HelixJobSpec:
        assert isinstance(spec, _Spec)
        return _compile("", spec, spec)


def _widget_runner(spec: BaseModel) -> str:
    assert isinstance(spec, _Spec)
    return "gym" if spec.label == "x" else "harbor"


class _Submission:
    """One create request, and what the route did with it."""

    def __init__(self) -> None:
        self.caller_client = MagicMock(name="caller_client")
        self.service_client = MagicMock(name="service_client")
        self.jobs = MagicMock()
        self.jobs.with_retry = MagicMock(return_value=self.jobs)
        # The route's reply needs a whole job record; these tests read what it sent instead.
        self.jobs.create_job = AsyncMock(side_effect=RuntimeError("stop after create"))
        self.jobs.list_execution_profiles = AsyncMock(return_value=[SimpleNamespace(provider="gpu", profile="default")])
        self.from_client = MagicMock(return_value=self.jobs)
        self.service_clients: list[dict[str, Any]] = []
        self.authorized: list[tuple[str, str]] = []
        self.discarded = 0
        self.response: Any = None

    @property
    def sent(self) -> Any:
        return self.jobs.create_job.await_args.kwargs["body"]

    @property
    def sender(self) -> Any:
        """The client the create request went through."""
        return self.from_client.call_args.args[0]


def _post(
    provider: ServiceAttributesProvider | None,
    *,
    caller: object | None = None,
    auth_enabled: bool = True,
    denied: bool | str = False,
    dry_run: bool = False,
    stores_spec: bool = False,
    compiler: Any = _compile,
    output_location: str | None = None,
    transformer: Any = None,
    submission_metadata: Callable[[BaseModel], JobSubmissionMetadata] | None = None,
    generated_route: bool = False,
    attribute_submissions: bool = True,
    submission_runner: Callable[[BaseModel], str | None] | None = None,
    authorize_available: bool = True,
    custom_fields: dict[str, Any] | None = None,
) -> _Submission:
    """Post one create request. ``denied`` refuses every operation, or only those whose path contains it."""
    submission = _Submission()

    @asynccontextmanager
    async def service_client(**kwargs: Any):
        submission.service_clients.append(kwargs)
        yield submission.service_client

    async def authorize(method: str, path: str) -> None:
        submission.authorized.append((method, path))
        if denied is True or (isinstance(denied, str) and denied in path):
            raise HTTPException(status.HTTP_403_FORBIDDEN, "token scope does not allow this")

    async def discard() -> None:
        submission.discarded += 1

    async def store_spec(spec: _Spec, *args: object) -> StoredJobSpec:
        del args
        return StoredJobSpec(spec=spec, discard=discard)

    router = job_route_factory(
        service_name="widgets-source",
        job_type="Widget",
        job_input=_Spec,
        job_output=_Spec if transformer is not None else None,
        input_to_output=transformer,
        platform_job_config_compiler=compiler,
        route_options=[JobRouteOption.CORE, JobRouteOption.DRY_RUN],
        store_spec=store_spec if stores_spec else None,
        service_attributes=provider,
        acting_service="widgets" if provider is not None or submission_metadata is not None else None,
        submission_metadata=submission_metadata,
    )
    if generated_route:
        router = add_job_routes(
            _WidgetJob,
            service_name="widgets-source",
            acting_service="widgets",
            attribute_submissions=attribute_submissions,
            submission_runner=submission_runner,
        )
    app = FastAPI()
    app.include_router(router, prefix="/apis/widgets/v2/workspaces/{workspace:path}")
    app.dependency_overrides[get_nemo_client] = lambda: submission.caller_client
    app.dependency_overrides[get_entity_client] = lambda: MagicMock()
    if authorize_available:
        app.dependency_overrides[get_submission_authorizer] = lambda: authorize
    with (
        patch(f"{_FACTORY}.AsyncJobsClient.from_client", submission.from_client),
        patch(f"{_FACTORY}.get_async_nemo_client", service_client),
        patch(f"{_FACTORY}.platform_auth_enabled", return_value=auth_enabled),
        patch(f"{_FACTORY}.current_auth_context", return_value=caller),
    ):
        client = TestClient(app, raise_server_exceptions=False)
        submission.response = client.post(
            _CREATE_URL,
            params={"dry_run": "true"} if dry_run else None,
            json={"name": "widget-1", "spec": {"label": "x"}}
            | ({"output_location": output_location} if output_location else {})
            | ({"custom_fields": custom_fields} if custom_fields else {}),
        )
    return submission


def _caller() -> MagicMock:
    caller = MagicMock(name="auth_context", principal_on_behalf_of=None)
    caller.to_principal.return_value = "user-principal"
    return caller


def test_the_attributes_reach_the_jobs_create_request() -> None:
    submission = _post(_grant, caller=_caller())

    assert submission.sent.service_attributes == _GRANT
    assert submission.sent.source == "widgets-source"


def test_a_job_with_attributes_is_created_by_the_plugins_service_acting_for_the_caller() -> None:
    submission = _post(_grant, caller=_caller())

    assert submission.service_clients == [{"as_service": "widgets", "internal": True, "on_behalf_of": "user-principal"}]
    assert submission.sender is submission.service_client
    # Jobs checks the caller's permission, not the scopes of the caller's token, so the route checks those first:
    # creating the job, and creating the fileset Jobs allocates for its artifacts.
    assert submission.authorized == [_CREATE_JOBS, _CREATE_FILESETS]


def test_every_secret_and_fileset_the_job_references_is_checked_with_the_callers_token() -> None:
    submission = _post(_grant, caller=_caller(), compiler=_compile_with_references, output_location="results")

    assert submission.authorized == [
        _CREATE_JOBS,
        ("GET", "/apis/secrets/v2/workspaces/shared/secrets/nim-key"),
        ("GET", "/apis/files/v2/workspaces/shared/filesets/inputs"),
        ("GET", "/apis/secrets/v2/workspaces/team%2Fa/secrets/api-key"),
        # A named output fileset is read, not created.
        ("GET", "/apis/files/v2/workspaces/team%2Fa/filesets/results"),
    ]
    assert submission.sender is submission.service_client


@pytest.mark.parametrize("dry_run", [False, True], ids=["submit", "dry run"])
@pytest.mark.parametrize(
    "denied",
    ["/secrets/api-key", "/secrets/nim-key", "/filesets/inputs", "/filesets/results"],
    ids=["environment secret", "gateway credential", "input fileset", "output fileset"],
)
def test_a_token_that_may_create_jobs_but_not_read_what_the_job_references_is_refused(
    denied: str, dry_run: bool
) -> None:
    # The owner of the token may read all of these; the token's scopes may not, and the service's call would
    # carry the owner's permissions without them.
    submission = _post(
        _grant,
        caller=_caller(),
        compiler=_compile_with_references,
        output_location="results",
        denied=denied,
        dry_run=dry_run,
        stores_spec=True,
    )

    assert submission.response.status_code == 403
    submission.jobs.create_job.assert_not_awaited()
    assert submission.service_clients == []
    assert submission.discarded == 0


def _compile_with_filesets_but_no_providers(
    workspace: str, input_spec: _Spec, spec: _Spec, *args: object
) -> HelixJobSpec:
    platform_spec = _compile(workspace, input_spec, spec, *args)
    platform_spec.steps[0].gateway_read_filesets = ["shared/inputs"]
    return platform_spec


def test_an_input_fileset_on_a_step_with_no_gateway_providers_is_not_checked_as_jobs_does_not_read_it() -> None:
    submission = _post(
        _grant, caller=_caller(), compiler=_compile_with_filesets_but_no_providers, denied="/filesets/inputs"
    )

    assert submission.authorized == [_CREATE_JOBS, _CREATE_FILESETS]
    assert submission.sender is submission.service_client


@pytest.mark.parametrize("dry_run", [False, True], ids=["submit", "dry run"])
@pytest.mark.parametrize("denied", ["/jobs", "/filesets"])
def test_the_caller_must_be_allowed_to_create_the_job_and_its_fileset(denied: str, dry_run: bool) -> None:
    submission = _post(_grant, caller=_caller(), denied=denied, dry_run=dry_run)

    assert submission.response.status_code == 403
    submission.jobs.create_job.assert_not_awaited()
    assert submission.service_clients == []


def test_a_job_type_without_the_hook_leaves_those_checks_to_the_jobs_service() -> None:
    submission = _post(None, caller=_caller(), compiler=_compile_with_references, denied=True)

    assert submission.authorized == []
    assert submission.sender is submission.caller_client


def test_a_job_type_without_the_hook_sends_none_and_the_caller_creates_the_job() -> None:
    submission = _post(None, caller=_caller())

    assert submission.sent.service_attributes is None
    assert "service_attributes" not in submission.sent.model_dump(exclude_unset=True)
    assert submission.service_clients == []
    assert submission.sender is submission.caller_client
    assert submission.authorized == []


@pytest.mark.parametrize("nothing", [None, {}])
def test_a_hook_that_returns_none_sends_none_and_the_caller_creates_the_job(nothing: dict[str, Any] | None) -> None:
    submission = _post(lambda spec, workspace, job_name: nothing, caller=_caller())

    assert "service_attributes" not in submission.sent.model_dump(exclude_unset=True)
    assert submission.service_clients == []
    assert submission.sender is submission.caller_client


def test_an_async_hook_is_awaited() -> None:
    async def grant(spec: _Spec, workspace: str, job_name: str | None) -> dict[str, Any]:
        return {"widget_grant": {"job": job_name, "workspace": workspace, "kind": spec.label}}

    submission = _post(grant, caller=_caller())

    assert submission.sent.service_attributes == {
        "widget_grant": {"job": "widget-1", "workspace": "team/a", "kind": "x"}
    }


@pytest.mark.parametrize(
    ("auth_enabled", "caller"),
    [(False, _caller()), (True, None)],
    ids=["auth off", "no request principal"],
)
def test_without_a_caller_to_act_for_the_caller_creates_the_job(auth_enabled: bool, caller: object | None) -> None:
    # Jobs ignores the attributes with auth off, so sending them as the caller is harmless.
    submission = _post(_grant, caller=caller, auth_enabled=auth_enabled)

    assert submission.sent.service_attributes == _GRANT
    assert submission.service_clients == []
    assert submission.sender is submission.caller_client
    assert submission.authorized == []


def test_a_caller_whose_token_may_not_create_jobs_is_refused_before_anything_is_stored_or_sent() -> None:
    submission = _post(_grant, caller=_caller(), denied=True, stores_spec=True)

    assert submission.response.status_code == 403
    submission.jobs.create_job.assert_not_awaited()
    assert submission.service_clients == []
    assert submission.discarded == 0


def test_a_refused_token_stops_the_create_before_the_writes_it_deferred() -> None:
    # A deferred write, such as a files snapshot, has no undo once the create is refused.
    written: list[str] = []

    async def transform(spec: _Spec, *args: object, defer: Any) -> _Spec:
        del args

        async def write(canonical: _Spec) -> _Spec:
            written.append(canonical.label)
            return canonical

        defer(write)
        return spec

    refused = _post(_grant, caller=_caller(), transformer=transform, denied="/filesets")

    assert refused.response.status_code == 403
    assert written == []

    allowed = _post(_grant, caller=_caller(), transformer=transform)

    assert written == ["x"]
    # The spec compiled after the write asks for nothing new, so no operation is checked twice.
    assert allowed.authorized == [_CREATE_JOBS, _CREATE_FILESETS]
    assert allowed.sender is allowed.service_client


def test_a_dry_run_asks_for_no_attributes_or_lifecycle_metadata() -> None:
    provider = MagicMock(return_value=_GRANT)
    metadata = MagicMock(return_value=JobSubmissionMetadata(job_type="widget"))

    submission = _post(provider, caller=_caller(), dry_run=True, submission_metadata=metadata)

    assert submission.response.status_code == 200
    assert submission.authorized == [_CREATE_JOBS, _CREATE_FILESETS]
    provider.assert_not_called()
    metadata.assert_not_called()
    assert submission.service_clients == []


def test_attributes_the_jobs_service_would_refuse_fail_the_create_as_unprocessable() -> None:
    submission = _post(lambda spec, workspace, job_name: {"not a valid name": 1}, caller=_caller())

    assert submission.response.status_code == 422
    submission.jobs.create_job.assert_not_awaited()


def test_a_hook_needs_the_service_that_creates_its_jobs() -> None:
    with pytest.raises(ValueError, match="service_attributes requires acting_service"):
        job_route_factory(
            service_name="widgets-source",
            job_type="Widget",
            job_input=_Spec,
            platform_job_config_compiler=_compile,
            service_attributes=_grant,
        )


@pytest.mark.parametrize(
    ("submission_runner", "expected_attribution"),
    [
        (None, {"job_type": "widget"}),
        (_widget_runner, {"job_type": "widget", "runner": "gym"}),
    ],
    ids=["omits runner by default", "includes runner from callback"],
)
def test_generated_job_route_attaches_attribution_on_the_delegated_create(
    submission_runner: Callable[[BaseModel], str | None] | None,
    expected_attribution: dict[str, str],
) -> None:
    submission = _post(
        None,
        caller=_caller(),
        generated_route=True,
        submission_runner=submission_runner,
        custom_fields={JOB_SUBMISSION_METADATA_KEY: {"job_type": "spoofed", "runner": "harbor"}, "team": "example"},
    )

    assert submission.sender is submission.service_client
    assert submission.service_clients == [{"as_service": "widgets", "internal": True, "on_behalf_of": "user-principal"}]
    assert submission.authorized == [_CREATE_JOBS, _CREATE_FILESETS]
    assert submission.sent.custom_fields[JOB_SUBMISSION_METADATA_KEY] == {
        **expected_attribution,
        "use_submitter_quota": True,
    }
    assert submission.sent.custom_fields["team"] == "example"
    assert submission.sent.service_attributes is None


@pytest.mark.parametrize(
    ("auth_enabled", "authorize_available"),
    [(False, True), (True, False)],
    ids=["auth disabled", "no caller authorizer"],
)
def test_generated_route_with_no_scoped_delegation_uses_caller_and_strips_attribution(
    auth_enabled: bool, authorize_available: bool
) -> None:
    submission = _post(
        None,
        caller=_caller(),
        generated_route=True,
        auth_enabled=auth_enabled,
        authorize_available=authorize_available,
        custom_fields={JOB_SUBMISSION_METADATA_KEY: {"job_type": "spoofed", "use_submitter_quota": True}},
    )

    assert submission.service_clients == []
    assert submission.sender is submission.caller_client
    assert submission.authorized == []
    assert JOB_SUBMISSION_METADATA_KEY not in submission.sent.custom_fields


@pytest.mark.parametrize(
    ("provider", "route_options"),
    [
        pytest.param(None, {"generated_route": True, "submission_runner": _widget_runner}, id="no-grant-hook"),
        pytest.param(
            lambda *_: None,
            {"submission_metadata": lambda _: JobSubmissionMetadata(job_type="widget", runner="gym")},
            id="grant-hook-returned-none",
        ),
    ],
)
def test_already_delegated_grantless_job_uses_the_original_caller(
    provider: ServiceAttributesProvider | None, route_options: dict[str, Any]
) -> None:
    submission = _post(
        provider,
        caller=AuthContext(principal_id="service:upstream", principal_on_behalf_of="user-principal"),
        custom_fields={
            JOB_SUBMISSION_METADATA_KEY: {"job_type": "spoofed", "runner": "harbor", "use_submitter_quota": True},
            "team": "example",
        },
        **route_options,
    )

    submission.jobs.create_job.assert_awaited_once()
    assert submission.sender is submission.caller_client
    assert submission.service_clients == []
    assert submission.sent.service_attributes is None
    assert JOB_SUBMISSION_METADATA_KEY not in submission.sent.custom_fields
    assert submission.sent.custom_fields["team"] == "example"


@pytest.mark.parametrize(
    "caller",
    [
        _caller(),
        AuthContext(principal_id="service:upstream", principal_on_behalf_of="user-principal"),
    ],
    ids=["user", "already-delegated"],
)
def test_delegated_job_can_carry_both_a_grant_and_trusted_lifecycle_attribution(caller: object) -> None:
    submission = _post(
        _grant,
        caller=caller,
        submission_metadata=lambda _: JobSubmissionMetadata(job_type="widget", runner="gym"),
        custom_fields={JOB_SUBMISSION_METADATA_KEY: {"job_type": "spoofed", "runner": "harbor"}},
    )

    assert submission.sender is submission.service_client
    assert submission.authorized == [_CREATE_JOBS, _CREATE_FILESETS]
    assert submission.sent.service_attributes == _GRANT
    assert submission.sent.custom_fields[JOB_SUBMISSION_METADATA_KEY] == {"job_type": "widget", "runner": "gym"}


def test_delegated_job_grant_does_not_forward_user_supplied_lifecycle_attribution() -> None:
    submission = _post(
        _grant,
        caller=_caller(),
        custom_fields={JOB_SUBMISSION_METADATA_KEY: {"job_type": "spoofed", "runner": "harbor"}},
    )

    assert submission.sender is submission.service_client
    assert submission.sent.service_attributes == _GRANT
    assert JOB_SUBMISSION_METADATA_KEY not in submission.sent.custom_fields


def test_attributed_submission_rechecks_the_callers_scopes_when_deferred_writes_change_the_spec() -> None:
    async def transform(spec: _Spec, *args: object, defer: Any) -> _Spec:
        del args

        async def deferred_write(canonical: _Spec) -> _Spec:
            return canonical.model_copy(update={"label": "needs-secret"})

        defer(deferred_write)
        return spec

    def compile_job(workspace: str, input_spec: _Spec, spec: _Spec, *args: object) -> HelixJobSpec:
        compiler = _compile_with_references if spec.label == "needs-secret" else _compile
        return compiler(workspace, input_spec, spec, *args)

    submission = _post(
        None,
        caller=_caller(),
        submission_metadata=lambda _: JobSubmissionMetadata(job_type="widget"),
        compiler=compile_job,
        transformer=transform,
        denied="/secrets/api-key",
    )

    assert submission.response.status_code == 403
    assert submission.authorized[:2] == [_CREATE_JOBS, _CREATE_FILESETS]
    assert ("GET", "/apis/secrets/v2/workspaces/team%2Fa/secrets/api-key") in submission.authorized
    assert submission.service_clients == []
    submission.jobs.create_job.assert_not_awaited()


def test_an_acting_service_alone_keeps_generated_jobs_on_the_original_caller_path() -> None:
    submission = _post(
        None,
        caller=_caller(),
        generated_route=True,
        attribute_submissions=False,
        denied=True,
    )

    assert submission.sender is submission.caller_client
    assert submission.service_clients == []
    assert submission.authorized == []
    assert JOB_SUBMISSION_METADATA_KEY not in submission.sent.custom_fields
