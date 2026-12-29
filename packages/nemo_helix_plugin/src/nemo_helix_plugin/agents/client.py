# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Typed HTTP clients for the Agents service.

Wraps the endpoint functions from ``agents.endpoints`` as direct methods
using the ``method()`` descriptor, following the files/models pattern.
"""

from __future__ import annotations

from nemo_helix_plugin.agents import endpoints
from nemo_helix_plugin.client.client import AsyncNemoClient, NemoClient
from nemo_helix_plugin.client.method import method


class _AgentsMethods:
    create_sample_agent = method(endpoints.create_sample_agent)
    list_post_run_actions = method(endpoints.list_post_run_actions)
    list_plugin_managed_agent_types = method(endpoints.list_plugin_managed_agent_types)
    get_agent = method(endpoints.get_agent)
    list_agents = method(endpoints.list_agents)
    register_agent = method(endpoints.register_agent)
    delete_agent = method(endpoints.delete_agent)
    acquire_redeploy_lock = method(endpoints.acquire_redeploy_lock)
    renew_redeploy_lock = method(endpoints.renew_redeploy_lock)
    release_redeploy_lock = method(endpoints.release_redeploy_lock)
    get_deployment = method(endpoints.get_deployment)
    list_deployments = method(endpoints.list_deployments)
    create_deployment = method(endpoints.create_deployment)
    delete_deployment = method(endpoints.delete_deployment)
    list_deployment_modes = method(endpoints.list_deployment_modes)
    get_deployment_logs = method(endpoints.get_deployment_logs)
    stream_deployment_logs = method(endpoints.stream_deployment_logs)
    create_session = method(endpoints.create_session)
    list_sessions = method(endpoints.list_sessions)
    get_session = method(endpoints.get_session)
    close_session = method(endpoints.close_session)
    delete_session = method(endpoints.delete_session)
    create_environment_spec = method(endpoints.create_environment_spec)
    list_environment_specs = method(endpoints.list_environment_specs)
    get_environment_spec = method(endpoints.get_environment_spec)
    delete_environment_spec = method(endpoints.delete_environment_spec)
    create_environment = method(endpoints.create_environment)
    list_environments = method(endpoints.list_environments)
    get_environment = method(endpoints.get_environment)
    delete_environment = method(endpoints.delete_environment)
    create_compute_spec = method(endpoints.create_compute_spec)
    list_compute_specs = method(endpoints.list_compute_specs)
    get_compute_spec = method(endpoints.get_compute_spec)
    delete_compute_spec = method(endpoints.delete_compute_spec)
    create_skill = method(endpoints.create_skill)
    list_skills = method(endpoints.list_skills)
    get_skill = method(endpoints.get_skill)
    delete_skill = method(endpoints.delete_skill)
    create_schedule = method(endpoints.create_schedule)
    list_schedules = method(endpoints.list_schedules)
    get_schedule = method(endpoints.get_schedule)
    delete_schedule = method(endpoints.delete_schedule)
    run_schedule = method(endpoints.run_schedule)
    pause_schedule = method(endpoints.pause_schedule)
    resume_schedule = method(endpoints.resume_schedule)
    invoke_agent = method(endpoints.invoke_agent)
    invoke_deployment = method(endpoints.invoke_deployment)
    create_execute_job = method(endpoints.create_execute_job)
    get_execute_job = method(endpoints.get_execute_job)
    list_execute_job_results = method(endpoints.list_execute_job_results)
    create_agent_job = method(endpoints.create_agent_job)
    list_agent_jobs = method(endpoints.list_agent_jobs)
    get_agent_job = method(endpoints.get_agent_job)
    delete_agent_job = method(endpoints.delete_agent_job)
    cancel_agent_job = method(endpoints.cancel_agent_job)
    list_agent_job_logs = method(endpoints.list_agent_job_logs)
    list_agent_job_results = method(endpoints.list_agent_job_results)
    get_agent_job_status = method(endpoints.get_agent_job_status)
    get_agent_job_result = method(endpoints.get_agent_job_result)
    download_agent_job_result = method(endpoints.download_agent_job_result)


class AgentsClient(_AgentsMethods, NemoClient):
    """Sync client for the Agents service API."""


class AsyncAgentsClient(_AgentsMethods, AsyncNemoClient):
    """Async client for the Agents service API."""
