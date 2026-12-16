# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""The Jobs ``source`` values for executable Evals Jobs.

Shared by the code that creates the Jobs (``add_job_routes`` and the taskset run controller) and the job-runtime
result routes, which keep any other Job from writing an eval record. ``source`` is a plain create field, so it keeps
non-evals Jobs out without proving Evals created the Job.
"""

#: Standalone ``agent-evaluate`` Jobs, Gym targets included. Distinct from :data:`EVALUATE_JOB_SOURCE`: a shared
#: source makes each collection's list endpoint 500 when it renders the other type's spec.
AGENT_EVAL_JOB_SOURCE = "nemo-evals.agent-evaluate"

#: Row ``evaluate`` Jobs: the source ``add_job_routes`` would derive from ``EvaluateJob``'s package.
EVALUATE_JOB_SOURCE = "nemo-evals"

#: Taskset task Jobs; with the name, spec and platform spec it marks a Job as the run's.
TASK_JOB_SOURCE = "evals.harbor-task"

#: BEIR retrieval evaluation Jobs use a separate source to keep collection spec shapes distinct.
RETRIEVE_EVAL_JOB_SOURCE = "nemo-evals.retrieve-eval"
