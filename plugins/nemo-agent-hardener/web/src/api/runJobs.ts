// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import {
  agentHardenerCancelJob,
  agentHardenerCancelSynthBenignJob,
  agentHardenerDeleteJob,
  agentHardenerDeleteRun,
  agentHardenerDeleteSynthBenignJob,
  agentHardenerListRuns,
} from '@agent-hardener/generated/api';
import type { AgentHardenerRun } from '@agent-hardener/generated/schema';
import { isAxiosError } from 'axios';

interface RunJobTarget {
  workspace: string;
  name: string;
}

// Historical run records carry a job ID, but no job kind. Let the isolated
// endpoints resolve ownership instead of guessing from run names or outcomes.
// Only a 404 permits trying the sibling; auth/server/network failures propagate.
const inJobCollection = async (
  { workspace, name }: RunJobTarget,
  warGame: (workspace: string, name: string) => Promise<unknown>,
  synth: (workspace: string, name: string) => Promise<unknown>
): Promise<void> => {
  try {
    await warGame(workspace, name);
  } catch (error) {
    if (!isAxiosError(error) || error.response?.status !== 404) {
      throw error;
    }
    await synth(workspace, name);
  }
};

export const cancelRunJob = (target: RunJobTarget): Promise<void> =>
  inJobCollection(target, agentHardenerCancelJob, agentHardenerCancelSynthBenignJob);

export const deleteRunWithJob = async (
  workspace: string,
  run: { name: string; job_id?: string }
): Promise<void> => {
  // Keep the run record on auth/server/network failures, but allow retries after
  // successful job cleanup followed by failed run deletion (or a purged job).
  if (run.job_id) {
    try {
      await inJobCollection(
        { workspace, name: run.job_id },
        agentHardenerDeleteJob,
        agentHardenerDeleteSynthBenignJob
      );
    } catch (error) {
      // A 404 escapes inJobCollection only after both job collections return 404.
      // Treat that as completed cleanup for deletion only, never cancellation.
      if (!isAxiosError(error) || error.response?.status !== 404) {
        throw error;
      }
    }
  }
  await agentHardenerDeleteRun(workspace, run.name);
};

interface RunPoll {
  attempts: number;
  intervalMs: number;
  /** Checked before each attempt; true gives up, e.g. once the job has failed. */
  stop?: () => boolean;
}

// A service-driven job creates its run record shortly after it starts, linked by job_id. Resolves to that
// run's name, or undefined if it never appeared.
export const waitForJobRun = async (
  workspace: string,
  manifestId: string,
  jobName: string,
  { attempts, intervalMs, stop }: RunPoll
): Promise<string | undefined> => {
  for (let attempt = 0; attempt < attempts && !stop?.(); attempt++) {
    const name = await findJobRun(workspace, manifestId, jobName);
    if (name) {return name;}
    await new Promise((resolve) => setTimeout(resolve, intervalMs));
  }
  return undefined;
};

// One request per attempt: the newest runs of the job's own manifest, where a just-created run is always on
// the first page however many runs the workspace has.
const findJobRun = async (
  workspace: string,
  manifestId: string,
  jobName: string
): Promise<string | undefined> => {
  const { data } = await agentHardenerListRuns(workspace, {
    sort: '-created_at',
    page_size: 100,
    filter: { manifest_id: manifestId },
  });
  return (data as AgentHardenerRun[] | undefined)?.find((r) => r.job_id === jobName)?.name;
};
