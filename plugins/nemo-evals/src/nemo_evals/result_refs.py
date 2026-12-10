# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Whether a result ref is a Job's own result from its current attempt."""

from filesets import parse_fileset_ref
from nemo_helix_plugin.jobs.types import HelixJobResponse, job_artifact_base_path


def ref_refusal(job: HelixJobResponse, ref: str, name: str, workspace: str) -> str | None:
    """Why ``ref`` isn't ``job``'s own result ``name`` from its current attempt in ``workspace``; None when it is.

    A Job's results live at ``results/<attempt>/<name>`` in its Jobs-allocated fileset, nested under
    ``jobs/<job>`` when the Job was given an ``output_location`` (``job_artifact_base_path``). Jobs stores
    whatever URL a worker registers, so the path is checked here:

    - ``invalid_result``: the ref doesn't name a workspace and a fileset;
    - ``foreign_result``: any other workspace, fileset, attempt or path.
    """
    try:
        ref_workspace, fileset, path = parse_fileset_ref(ref, workspace_fallback=None)
    except Exception:
        return "invalid_result"
    if not ref_workspace or not fileset:
        return "invalid_result"
    if not job.attempt_id:
        return "foreign_result"  # no attempt, no own result path
    own_path = f"results/{job.attempt_id}/{name}"
    if (base := job_artifact_base_path(job.name, job.output_location)) is not None:
        own_path = f"{base}/{own_path}"
    own = ref_workspace == workspace and fileset == job.fileset and path.rstrip("/") == own_path
    return None if own else "foreign_result"
