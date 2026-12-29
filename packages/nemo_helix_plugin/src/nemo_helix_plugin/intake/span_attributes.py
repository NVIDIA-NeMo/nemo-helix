# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Span attributes that producers and Intake agree on, so a model call's usage is counted once per session.

See "Counting model usage once" in ``services/intake/README.md``.
"""

GATEWAY_CALL_ATTRIBUTE = "nemo.inference_gateway.call"
"""``True`` on the span the Inference Gateway records for one upstream model call it served, after routing.

Set it on one leaf span per billed call, carrying the usage the provider reported. When the caller sent a W3C
``traceparent``, put the span under the caller's span, in the caller's trace: Intake then counts it instead of the
caller's spans for the same call.
"""

USAGE_SUPERSEDED_ATTRIBUTE = "nemo.usage.superseded_by_gateway"
"""``True`` on the root span of an agent's trace whose model calls the gateway recorded in another trace of the session.

Set it only when every model call the trace reports went through a gateway model that records calls. For each metric
the gateway's spans report, Intake then stops adding this trace's usage to the session. The trace keeps its own totals,
and a metric the gateway doesn't report still counts from it.
"""

JOB_NAME_ATTRIBUTE = "nemo.job.name"
"""Name of the ``agents.execute`` job that ran the agent, on the root span of the trace the agent exported.

The job writes this and the two schedule attributes to the trace's ATIF ``agent.extra``; Intake copies them onto the
root span, and tells traces of jobs from live ones by them.
"""

SCHEDULE_NAME_ATTRIBUTE = "nemo.schedule.name"
"""Name of the AgentSchedule the job ran for, whether it came due or someone ran it now."""

SCHEDULE_TRIGGER_ATTRIBUTE = "nemo.schedule.trigger"
"""``scheduled`` when the schedule came due, ``manual`` when someone ran it now."""

EVAL_SESSION_ATTRIBUTE = "nemo.eval.session_id"
"""The eval's session id for one row, ``<run id>:<trial id>``, on the root span of the agent trace that row produced.

An agent run by a dataset eval carries it in its ATIF ``agent.extra``; Intake copies it onto the root span so the eval
can find that row's trace and score it, instead of publishing a trace of its own.
"""
