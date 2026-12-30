// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { Link } from '@nemo/common/src/components/PrefetchLink';
import type { Trace } from '@nemo/sdk/generated/platform/schema';
import { Anchor } from '@nvidia/foundations-react-core';
import { TRACE_RUN_SOURCE_LABELS } from '@studio/components/IntakeLists/traceRunSource';
import { getWorkspaceJobDetailRoute } from '@studio/routes/utils';
import { EMPTY_VALUE } from '@studio/util/intakeTelemetry';
import type { FC } from 'react';

/** What started a trace's run, linked to the job that ran it when one did. */
export const TraceRunSourceCell: FC<{ trace: Trace }> = ({ trace }) => {
  const label = trace.run_source ? TRACE_RUN_SOURCE_LABELS[trace.run_source] : EMPTY_VALUE;
  if (!trace.job_name) {
    return <>{label}</>;
  }
  return (
    <Anchor asChild>
      <Link
        to={getWorkspaceJobDetailRoute(trace.workspace, trace.job_name)}
        aria-label={`${label}: ${trace.job_name}`}
      >
        {label}
      </Link>
    </Anchor>
  );
};
