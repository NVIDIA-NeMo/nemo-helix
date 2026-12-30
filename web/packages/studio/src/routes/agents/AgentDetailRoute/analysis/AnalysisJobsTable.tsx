// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { getErrorMessage } from '@nemo/common/src/api/common/utils';
import { StudioDataView } from '@nemo/common/src/components/DataView/StudioDataView';
import { EntityEmptyState } from '@nemo/common/src/components/EntityEmptyState';
import { ErrorPanel } from '@nemo/common/src/components/ErrorPanel';
import { RelativeTime } from '@nemo/common/src/components/RelativeTime';
import { type BadgeStatus, StatusBadge } from '@nemo/common/src/components/StatusBadge';
import { useRowLinks } from '@nemo/common/src/hooks/useRowNavigation';
import { useStudioDataViewState } from '@nemo/common/src/hooks/useStudioDataViewState';
import { useAgentsListExecuteJobs } from '@nemo/sdk/generated/agents/agents';
import { type ExecuteJob, ExecuteJobsSortField } from '@nemo/sdk/generated/agents/schema';
import type { HelixJobStatus } from '@nemo/sdk/generated/platform/schema';
import { Text } from '@nvidia/foundations-react-core';
import { analysisJobStatus } from '@studio/api/insightsAnalysis';
import { analysisRunsParams, runPollInterval } from '@studio/api/useLatestAnalysisRun';
import { getWorkspaceJobDetailRoute } from '@studio/routes/utils';
import { formatDateTime } from '@studio/util/date';
import { keepPreviousData } from '@tanstack/react-query';
import type { ComponentProps, FC } from 'react';

type MakeColumns = ComponentProps<typeof StudioDataView<ExecuteJob>>['makeColumns'];

const RUN_BADGES: Partial<Record<HelixJobStatus, { status: BadgeStatus; label: string }>> = {
  created: { status: 'pending', label: 'Queued' },
  queued: { status: 'pending', label: 'Queued' },
  pending: { status: 'pending', label: 'Queued' },
  active: { status: 'active', label: 'Running' },
  error: { status: 'error', label: 'Failed' },
};

const contextString = (job: ExecuteJob, key: string): string | undefined => {
  const value = job.spec.context?.[key];
  return typeof value === 'string' && value ? value : undefined;
};

const requestStatusFor = (failed: boolean, loading: boolean) => {
  if (failed) {
    return 'error';
  }
  if (loading) {
    return 'loading';
  }
  return undefined;
};

const makeColumns: MakeColumns = ({ accessor }) => [
  accessor('status', {
    header: 'Status',
    enableSorting: false,
    size: 120,
    cell({ row }) {
      const status = analysisJobStatus(row.original);
      const badge = (status && RUN_BADGES[status]) ?? { status, label: undefined };
      return <StatusBadge status={badge.status} label={badge.label} />;
    },
  }),
  accessor('name', {
    header: 'Job',
    enableSorting: false,
    size: 260,
    cell({ row }) {
      return <Text className="font-bold break-all">{row.original.name}</Text>;
    },
  }),
  accessor('spec', {
    id: 'since',
    header: 'Traces since',
    enableSorting: false,
    size: 180,
    cell({ row }) {
      const since = contextString(row.original, 'since');
      return <Text>{since ? formatDateTime(since) : 'All history'}</Text>;
    },
  }),
  accessor('spec', {
    id: 'fast_model',
    header: 'Fast model',
    enableSorting: false,
    size: 180,
    cell({ row }) {
      return <Text className="truncate">{contextString(row.original, 'fast_model') ?? '—'}</Text>;
    },
  }),
  accessor('created_at', {
    header: 'Requested',
    enableSorting: true,
    size: 140,
    cell({ row }) {
      return row.original.created_at ? (
        <RelativeTime datetime={row.original.created_at} />
      ) : (
        <Text>—</Text>
      );
    },
  }),
];

interface AnalysisJobsTableProps {
  workspace: string;
  agent: string;
}

export const AnalysisJobsTable: FC<AnalysisJobsTableProps> = ({ workspace, agent }) => {
  const rowLinks = useRowLinks((row: ExecuteJob) =>
    row.name ? getWorkspaceJobDetailRoute(workspace, row.name) : undefined
  );
  const dataViewState = useStudioDataViewState({
    defaultSort: [{ id: 'created_at', desc: true }],
  });
  const ascending = dataViewState.sorting.state[0]?.desc === false;

  const { data, isFetching, isPlaceholderData, error } = useAgentsListExecuteJobs(
    workspace,
    analysisRunsParams(agent, {
      page: dataViewState.pagination.state.pageIndex + 1,
      page_size: dataViewState.pagination.state.pageSize,
      sort: ascending ? ExecuteJobsSortField.created_at : ExecuteJobsSortField['-created_at'],
    }),
    {
      query: {
        placeholderData: keepPreviousData,
        refetchInterval: ({ state }) => runPollInterval(state.data, state.fetchFailureCount),
      },
    }
  );

  return (
    <StudioDataView
      dataViewState={dataViewState}
      makeColumns={makeColumns}
      {...rowLinks}
      attributes={{
        DataViewRoot: {
          data: data?.data ?? [],
          totalCount: data?.pagination?.total_results,
          requestStatus: requestStatusFor(!!error, isFetching && (isPlaceholderData || !data)),
        },
        DataViewTableContent: {
          renderEmptyState: () => <EntityEmptyState entity="analysisRuns" variant="first-use" />,
          renderErrorState: () => (
            <ErrorPanel
              errorMessage={getErrorMessage(error ?? new Error('Failed to fetch analysis runs'))}
            />
          ),
        },
      }}
    />
  );
};
