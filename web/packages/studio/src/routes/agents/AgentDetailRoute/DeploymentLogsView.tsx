// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { LogViewer } from '@nemo/common/src/components/LogViewer';
import { logger } from '@nemo/common/src/utils/logger';
import {
  agentsStreamDeploymentLogs,
  useAgentsGetDeploymentLogs,
} from '@nemo/sdk/generated/agents/agent-deployments';
import type { AgentDeploymentStatus } from '@nemo/sdk/generated/agents/schema';
import type { HelixJobLog } from '@nemo/sdk/generated/platform/schema';
import { useOidcBearerToken } from '@studio/providers/auth/useOidcBearerToken';
import { asRecord } from '@studio/util/guards';
import { streamSse } from '@studio/util/sseStream';
import { type FC, useEffect, useMemo, useState } from 'react';

interface DeploymentLogsViewProps {
  workspace: string;
  deploymentName: string;
  status?: AgentDeploymentStatus;
}

const TAIL_LINES = 500;
const MAX_STREAMED_LINES = 5000;
const EMPTY_MESSAGE = 'No log output yet — the deployment may not have started writing.';
const FAILED_EMPTY_MESSAGE =
  'No logs are available. The deployment failed before writing any output.';

const parseLogLine = (data: string): HelixJobLog | undefined => {
  let decoded: unknown;
  try {
    decoded = JSON.parse(data);
  } catch {
    return undefined;
  }
  const line = asRecord(decoded);
  if (typeof line?.timestamp !== 'string' || typeof line.message !== 'string') {
    return undefined;
  }
  return { timestamp: line.timestamp, message: line.message, job: '', job_step: '', job_task: '' };
};

export const DeploymentLogsView: FC<DeploymentLogsViewProps> = ({
  workspace,
  deploymentName,
  status,
}) => {
  const { data, isLoading } = useAgentsGetDeploymentLogs(
    workspace,
    deploymentName,
    { tail: TAIL_LINES },
    { query: { staleTime: 5000 } }
  );

  const [streamedLines, setStreamedLines] = useState<HelixJobLog[]>([]);
  const [isStreamOpen, setIsStreamOpen] = useState(false);

  const accessToken = useOidcBearerToken();
  const tailOffset = data?.next_offset;

  // Also keyed on tailOffset: a refetch re-baselines `data` to the latest tail and
  // reopens the stream from the new offset, so lines buffered against the old offset
  // would otherwise be rendered a second time after the ones `data` already carries.
  useEffect(() => {
    setStreamedLines([]);
  }, [deploymentName, tailOffset]);

  useEffect(() => {
    if (!deploymentName || isLoading) {
      return;
    }
    const controller = new AbortController();
    void streamSse(
      (headers, signal) =>
        agentsStreamDeploymentLogs(
          workspace,
          deploymentName,
          {
            headers: accessToken ? { ...headers, Authorization: `Bearer ${accessToken}` } : headers,
          },
          signal
        ),
      {
        signal: controller.signal,
        initialLastEventId: tailOffset != null ? String(tailOffset) : undefined,
        onOpen: () => setIsStreamOpen(true),
        onEvent: (event) => {
          const line = parseLogLine(event.data);
          if (!line) {
            return;
          }
          setStreamedLines((prev) => {
            const next = [...prev, line];
            return next.length > MAX_STREAMED_LINES
              ? next.slice(next.length - MAX_STREAMED_LINES)
              : next;
          });
        },
        onError: (err) => {
          setIsStreamOpen(false);
          logger.warn(`Log stream interrupted for deployment ${deploymentName}; retrying`, err);
        },
      }
    );
    return () => {
      controller.abort();
      setIsStreamOpen(false);
    };
  }, [workspace, deploymentName, accessToken, isLoading, tailOffset]);

  const logs = useMemo<HelixJobLog[]>(() => {
    const initial = (data?.data ?? []).map(
      (line): HelixJobLog => ({
        timestamp: line.timestamp,
        message: line.message,
        job: '',
        job_step: '',
        job_task: '',
      })
    );
    return [...initial, ...streamedLines];
  }, [data, streamedLines]);

  return (
    <LogViewer
      logs={logs}
      isLoading={isLoading && logs.length === 0}
      // The server keeps the SSE open for failed/deleting deployments, so the status decides.
      logStatus={
        isStreamOpen ? (status === 'failed' || status === 'deleting' ? 'ended' : 'live') : undefined
      }
      downloadFilename={`${deploymentName}.log`}
      fillHeight
      emptyMessage={status === 'failed' ? FAILED_EMPTY_MESSAGE : EMPTY_MESSAGE}
    />
  );
};
