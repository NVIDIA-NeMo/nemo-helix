# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import logging
import signal
import threading
import time

from nemo_helix_plugin.client.types import RetryPolicy
from nemo_helix_plugin.entities.client import EntitiesClient
from nemo_helix_plugin.jobs.client import JobsClient
from nemo_helix_plugin.workspaces.client import WorkspacesClient
from nhx.common.client_factory import get_nemo_client
from nhx.common.config import get_platform_config
from nhx.common.controller import ControllerManager, Loop, TimedLoopWaiter, TrackLastExecutionTime
from nhx.common.entities import SyncEntityClient
from nhx.common.service.api.health import wait_for_service_ready
from nhx.core.jobs.config import config as jobs_config
from nhx.core.jobs.config import profiles
from nhx.core.jobs.controllers.backends.registry import BackendRegistry
from nhx.core.jobs.controllers.concurrency_admission import ConcurrencyAdmission
from nhx.core.jobs.controllers.job_group_admission import JobGroupAdmission
from nhx.core.jobs.controllers.job_group_controller import JobGroupController
from nhx.core.jobs.controllers.reconciler import JobReconciler
from nhx.core.jobs.controllers.scheduler import JobScheduler

stop_signal = threading.Event()
logger = logging.getLogger(__name__)


def handle_sighup(signum, frame):
    stop_signal.set()


def run(parent_stop_signal: threading.Event | None = None):
    # Create logger after configuration is set up
    logger.info("Starting jobs controller")

    # Use provided stop signal or create our own
    if parent_stop_signal is None:
        # Register the handler for SIGINT and SIGTERM only if running standalone
        signal.signal(signal.SIGINT, handle_sighup)
        signal.signal(signal.SIGTERM, handle_sighup)
        local_stop_signal = stop_signal
    else:
        local_stop_signal = parent_stop_signal

    # Initialize components
    # Use service principal for controller - runs in background thread without user context
    nemo_client = get_nemo_client(
        as_service="jobs",
        internal=True,
        retry=RetryPolicy(
            max_retries=2,
            retryable_status_codes=(408, 409, 429),
            retry_all_server_errors=True,
            respect_retry_decision_headers=True,
            respect_retry_after_headers=True,
        ),
    )
    logger.debug("Platform client initialized successfully.")

    # from_config also prunes the shared ``profiles`` list so advertised executors
    # match backends that actually registered (e.g. Docker skipped when unavailable).
    backend_registry = BackendRegistry.from_config(nemo_client=nemo_client, profiles=profiles)
    logger.info("Executor backends registry initialized successfully.")

    # Wait for the jobs service to be ready before starting control loops (polls /status so we can start once jobs is ready)
    platform_config = get_platform_config()
    if not wait_for_service_ready(platform_config, "jobs", local_stop_signal):
        if local_stop_signal.is_set():
            logger.info("Shutdown requested before server became ready")
            return
        logger.warning("Server did not become ready in time, starting loops anyway")

    # Job scheduling loop
    admission = ConcurrencyAdmission(
        JobsClient.from_client(nemo_client),
        WorkspacesClient.from_client(nemo_client),
        executor_limits={
            (p.provider, p.profile): limit
            for p in profiles
            if (limit := getattr(p.config, "max_active_jobs", None)) is not None
        },
        max_active_jobs_per_workspace=jobs_config.max_active_jobs_per_workspace,
        max_active_jobs_per_user=jobs_config.max_active_jobs_per_user,
        system_entities=SyncEntityClient(EntitiesClient.from_client(nemo_client)).as_service("jobs", internal=True),
    )
    system_entities = SyncEntityClient(EntitiesClient.from_client(nemo_client))
    job_scheduler = JobScheduler(
        backend_registry,
        nemo_client,
        stop_signal=local_stop_signal,
        admission=admission,
        group_admission=JobGroupAdmission(system_entities, JobsClient.from_client(nemo_client)),
    )
    job_scheduler_monitored = TrackLastExecutionTime(job_scheduler)
    job_scheduler_loop = Loop(
        TimedLoopWaiter(jobs_config.schedule_interval_seconds, stop_signal=local_stop_signal),
        job_scheduler_monitored,
        stop_signal=local_stop_signal,
    )

    # Job reconciler loop
    job_reconciler = JobReconciler(backend_registry, nemo_client, stop_signal=local_stop_signal)
    job_reconciler_monitored = TrackLastExecutionTime(job_reconciler)
    job_reconciler_loop = Loop(
        TimedLoopWaiter(jobs_config.reconcile_interval_seconds, stop_signal=local_stop_signal),
        job_reconciler_monitored,
        shutdown_func=backend_registry.shutdown_all_backends,
        stop_signal=local_stop_signal,
    )

    # Group work owns a separate thread/event loop and cannot delay Job reconciliation.
    job_groups = JobGroupController(local_stop_signal)
    job_groups_loop = Loop(
        TimedLoopWaiter(jobs_config.group_reconcile_interval_seconds, stop_signal=local_stop_signal),
        TrackLastExecutionTime(job_groups),
        shutdown_func=job_groups.close,
        stop_signal=local_stop_signal,
    )

    # Register loops with ControllerManager
    controller_manager = ControllerManager.get_instance()
    controller_manager.register("job_scheduler", job_scheduler_loop)
    controller_manager.register("job_reconciler", job_reconciler_loop)
    controller_manager.register("job_groups", job_groups_loop)

    # Start control loops
    job_scheduler_loop.start()
    job_reconciler_loop.start()
    job_groups_loop.start()
    logger.info("Jobs controller started successfully")

    # Main loop
    while not local_stop_signal.is_set():
        time.sleep(1)

    logger.info("Shutting down control loops...")
    job_scheduler_loop.stop()
    job_reconciler_loop.stop()
    job_groups_loop.stop()

    for loop in [job_scheduler_loop, job_reconciler_loop, job_groups_loop]:
        loop.join()

    logger.info("All jobs control loops have been shut down.")
