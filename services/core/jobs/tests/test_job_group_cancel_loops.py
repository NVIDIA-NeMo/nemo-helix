# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Real group/API cancellation across two event loops in one process.

ASGI requests are dispatched onto the API loop even when issued by the controller
thread. Files/secrets and the executor are faked; Job/Attempt/Step transitions,
Entity Store, HTTP serialization and process-global dispatcher locks are real.
"""

import asyncio
import threading
from concurrent.futures import ThreadPoolExecutor

import httpx
from fastapi import FastAPI
from nemo_helix_plugin.client.types import RetryPolicy
from nemo_helix_plugin.jobs.client import AsyncJobsClient
from nemo_helix_plugin.jobs.group_types import CreateJobGroupMemberRequest
from nemo_helix_plugin.jobs.types import AuthContext as SubmitterContext
from nhx.common.auth import AuthClient, AuthContext, Principal, get_auth_client
from nhx.common.config import AuthConfig
from nhx.core.jobs.api.dependencies import dep_dispatcher
from nhx.core.jobs.api.v2.job_groups import endpoints as group_endpoints
from nhx.core.jobs.api.v2.jobs.endpoints import router as jobs_router
from nhx.core.jobs.app.dispatcher import _get_job_mutation_lock
from nhx.core.jobs.controllers.job_groups import JobGroupReconciler
from nhx.core.jobs.entities import HelixJob, HelixJobAttempt
from nhx.core.jobs.job_groups import HelixJobGroup, JobGroupControllerState, JobGroupMember, JobGroupSubmission


class ApiLoopTransport(httpx.AsyncBaseTransport):
    """Model HTTP's loop boundary without opening a listening socket."""

    def __init__(self, app: FastAPI, loop: asyncio.AbstractEventLoop):
        self.transport = httpx.ASGITransport(app=app)
        self.loop = loop

    async def handle_async_request(self, request):
        if asyncio.get_running_loop() is self.loop:
            return await self.transport.handle_async_request(request)
        future = asyncio.run_coroutine_threadsafe(self.transport.handle_async_request(request), self.loop)
        return await asyncio.wrap_future(future)


async def test_cancel_four_groups_uses_api_loop_for_contended_job_locks(
    mock_dispatcher, mock_store, sample_platform_job_request, monkeypatch
):
    app = FastAPI()
    app.include_router(jobs_router, prefix="/apis/jobs")
    app.include_router(group_endpoints.router, prefix="/apis/jobs")
    app.dependency_overrides[dep_dispatcher] = lambda: mock_dispatcher
    app.dependency_overrides[group_endpoints.get_job_group_store] = lambda: mock_store
    app.dependency_overrides[get_auth_client] = lambda: AuthClient(
        principal=Principal(id="service:jobs"), config=AuthConfig(enabled=False)
    )
    loop = asyncio.get_running_loop()
    api_thread = threading.get_ident()
    async with httpx.AsyncClient(transport=ApiLoopTransport(app, loop), base_url="http://test") as http:
        client = AsyncJobsClient(base_url="http://test", http_client=http, retry=RetryPolicy(max_retries=0))
        groups = []
        identities = []
        # Set up published work through the same routes the controller now uses.
        for number in range(4):
            group = await mock_store.create(
                HelixJobGroup(
                    name=f"cancel-loop-{number}",
                    workspace="default",
                    controller_state=JobGroupControllerState(),
                    submission=JobGroupSubmission(
                        source="test",
                        template=sample_platform_job_request.platform_spec,
                        members=[JobGroupMember(), JobGroupMember()],
                    ),
                ).with_auth_context(AuthContext(principal_id="submitter"))
            )
            for index in range(2):
                group.controller_state.claim_member(index, f"reserved-{number}-{index}")
                job = (
                    await client.create_job_group_member(
                        group=group.id,
                        index=index,
                        workspace="default",
                        body=CreateJobGroupMemberRequest(
                            job=sample_platform_job_request, submitter=SubmitterContext(principal_id="submitter")
                        ),
                    )
                ).data()
                attempt = (
                    await client.prepare_job_attempt(
                        job=job.id, attempt=f"reserved-{number}-{index}", workspace="default"
                    )
                ).data()
                identities.append((group.id, index, job.id, attempt.id))
                group.controller_state.record_job(index, job.id)
                group.controller_state.record_attempt(index, job.id, attempt.id)
                await client.publish_job_attempt(job=job.id, attempt=attempt.id, workspace="default")
            group = await mock_store.update(group)
            response = await http.post(f"/apis/jobs/v2/workspaces/default/job-groups/{group.id}/cancel")
            assert response.status_code == 202
            groups.append(group.id)

        locks = []
        attempted = asyncio.Event()

        def observe_acquire(acquire):
            async def observed():
                # Let acquire either enqueue its waiter or raise before releasing
                # the lock. A pre-acquire signal could release it too early.
                task = asyncio.create_task(acquire())
                await asyncio.sleep(0)
                loop.call_soon_threadsafe(attempted.set)
                return await task

            return observed

        for job in (await mock_store.list(HelixJob)).data:
            lock = _get_job_mutation_lock(job.name, job.workspace)
            await lock.acquire()
            # Actual contention binds asyncio.Lock to the API loop, as concurrent
            # API status/cancel requests do in the single-process platform.
            waiter = asyncio.create_task(lock.acquire())
            await asyncio.sleep(0)
            lock.release()
            await waiter
            locks.append(lock)
            monkeypatch.setattr(lock, "acquire", observe_acquire(lock.acquire))

        started = asyncio.Event()
        controller = JobGroupReconciler()

        async def cancel_passes():
            assert asyncio.get_running_loop() is not loop
            assert threading.get_ident() != api_thread
            loop.call_soon_threadsafe(started.set)
            for _ in range(4):
                for group_id in groups:
                    group = await mock_store.get_by_id(HelixJobGroup, group_id)
                    await controller.reconcile_group(group, mock_store, client)

        async def bounded_cancel_passes():
            await asyncio.wait_for(cancel_passes(), timeout=8)

        exited = threading.Event()

        def run_controller():
            try:
                asyncio.run(bounded_cancel_passes())
            finally:
                exited.set()

        pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="test-group-controller")
        future = loop.run_in_executor(pool, run_controller)
        try:
            await asyncio.wait_for(started.wait(), timeout=5)
            # Release only after a cancellation actually tries to acquire a held,
            # API-bound lock: old code fails cross-loop, HTTP queues on this loop.
            await asyncio.wait_for(attempted.wait(), timeout=5)
            for lock in locks:
                lock.release()
            await asyncio.wait_for(future, timeout=10)
        finally:
            for lock in locks:
                if lock.locked():
                    lock.release()
            try:
                # Keep the API loop available while the controller drains HTTP.
                await asyncio.wait_for(asyncio.shield(future), timeout=10)
            finally:
                assert exited.is_set(), "controller worker did not terminate"
                pool.shutdown(wait=True, cancel_futures=True)
        for group_id in groups:
            group = await mock_store.get_by_id(HelixJobGroup, group_id)
            assert group.controller_state.status.terminal
            assert all(group.member_state(i).outcome is not None for i in range(2))
        assert len(identities) == 8
        for group_id, index, job_id, attempt_id in identities:
            group = await mock_store.get_by_id(HelixJobGroup, group_id)
            member = group.member_state(index)
            assert (member.job_id, member.attempt_id) == (job_id, attempt_id)
            job = await mock_store.get_by_id(HelixJob, job_id)
            attempt = await mock_store.get_by_id(HelixJobAttempt, attempt_id)
            assert job.parent == group_id and job.current_attempt_id == attempt_id
            assert attempt.job == job_id
            assert job.status.is_terminal() and attempt.status.is_terminal()
