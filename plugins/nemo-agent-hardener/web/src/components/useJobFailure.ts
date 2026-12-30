// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { endedJobFailure, type JobFailure } from '@agent-hardener/api/jobFailure';
import { useToast } from '@agent-hardener/host';
import { CJobTerminalStatuses } from '@nemo/common';
import { useEffect, useRef } from 'react';

type PolledJob = Parameters<typeof endedJobFailure>[0];

// A polled job's failure once it ends without completing, announced with one toast per job so a failure the user
// started is never silent, even when the panel that shows it is off screen. A cancelled job is not announced as a
// failure. An `adopted` job, picked back up on a later visit, is announced only if it was still running when picked
// up: one that had already ended is old news, shown by the panel alone.
export const useJobFailure = (
  label: string,
  jobName: string,
  job: PolledJob,
  { adopted = false }: { adopted?: boolean } = {}
): JobFailure | undefined => {
  const toast = useToast();
  const failure = endedJobFailure(job);
  const live = Boolean(job?.status && !(CJobTerminalStatuses as string[]).includes(job.status));
  const seenLiveFor = useRef('');
  const announcedFor = useRef('');
  useEffect(() => {
    if (live) {seenLiveFor.current = jobName;}
    if (!failure || failure.cancelled || announcedFor.current === jobName) {return;}
    if (adopted && seenLiveFor.current !== jobName) {return;}
    announcedFor.current = jobName;
    toast.error(`${label} failed: ${failure.message}`);
  }, [failure, live, adopted, jobName, label, toast]);
  return failure;
};
