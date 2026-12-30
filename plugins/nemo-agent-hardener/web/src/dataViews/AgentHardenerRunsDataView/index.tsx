// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { rethrowApiError } from '@agent-hardener/api/apiError';
import { runDisplayStatus } from '@agent-hardener/api/jobFailure';
import { cancelRunJob, deleteRunWithJob } from '@agent-hardener/api/runJobs';
import {
  getAgentHardenerListRunsQueryKey,
  useAgentHardenerListRuns,
} from '@agent-hardener/generated/api';
import type { AgentHardenerRun, RunFilter } from '@agent-hardener/generated/schema';
import { useNotify, useToast, useWorkspace } from '@agent-hardener/host';
import { getAgentHardenerRunDetailsRoute } from '@agent-hardener/paths';
import { CANCEL_JOB_DESCRIPTION, CancelConfirmationModal, DeleteConfirmationModal, JOB_POLLING_INTERVAL_MS, QuickActionsMenuRoot, RelativeTime, StatusBadge, StudioDataView, TableEmptyState, getSortParam, useStudioDataViewState, withOperators, type StatusConfigEntry } from '@nemo/common';
import { Text } from '@nvidia/foundations-react-core';
import { keepPreviousData, useQueryClient } from '@tanstack/react-query';
import { ComponentProps, FC, useMemo, useState } from 'react';
import { useNavigate } from 'react-router';

type AgentHardenerRunWithId = AgentHardenerRun & { id: string };

// Agent Hardener run statuses aren't platform-job statuses, so map them explicitly for the badge.
const RUN_STATUS_CONFIG: Record<string, StatusConfigEntry> = {
  running: { label: 'Running', color: 'blue' },
  completed: { label: 'Completed', color: 'green' },
  failed: { label: 'Failed', color: 'red' },
  not_hardened: { label: 'Not hardened', color: 'yellow' },
};

const STATUS_FILTER_OPTIONS = [
  { label: 'Running', value: 'running' },
  { label: 'Completed', value: 'completed' },
  { label: 'Failed', value: 'failed' },
];

export const AgentHardenerRunsDataView: FC = () => {
  const navigate = useNavigate();
  const workspace = useWorkspace();
  const toast = useToast();
  const notify = useNotify();
  const queryClient = useQueryClient();
  const [toDelete, setToDelete] = useState<AgentHardenerRunWithId | null>(null);
  const [toCancel, setToCancel] = useState<{ name: string; jobId: string } | null>(null);

  const dataViewState = useStudioDataViewState({
    defaultSort: [{ id: 'created_at', desc: true }],
  });

  const invalidateRuns = () =>
    queryClient.invalidateQueries({ queryKey: getAgentHardenerListRunsQueryKey(workspace) });

  const { data: runsResponse, isLoading } = useAgentHardenerListRuns(
    workspace,
    {
      sort: getSortParam(dataViewState.sorting.state),
      page: dataViewState.pagination.state.pageIndex + 1,
      page_size: dataViewState.pagination.state.pageSize,
      filter: {
        ...((dataViewState.apiFilter.filter ?? {}) as RunFilter),
        ...(dataViewState.apiFilter.searchText
          ? withOperators<RunFilter>({ agent: { $like: dataViewState.apiFilter.searchText } })
          : {}),
      },
    },
    {
      query: {
        placeholderData: keepPreviousData,
        refetchInterval: JOB_POLLING_INTERVAL_MS,
        refetchOnMount: 'always',
        // Fail fast to the empty state instead of the app-default 3 retries (~7s of "loading")
        // when the agent-hardener service isn't reachable.
        retry: false,
      },
    }
  );

  const runs = useMemo<AgentHardenerRunWithId[]>(() => {
    const rows = (runsResponse?.data ?? []) as AgentHardenerRun[];
    return rows.map((run) => ({
      ...run,
      id: run.id || `${run.workspace ?? ''}/${run.name ?? ''}`,
    }));
  }, [runsResponse]);

  const totalResults =
    (runsResponse?.pagination as { total_results?: number } | undefined)?.total_results ?? 0;

  const makeColumns: ComponentProps<typeof StudioDataView<AgentHardenerRunWithId>>['makeColumns'] = (
    { accessor },
    { rowActionsColumn }
  ) => [
    accessor('name', { header: 'Run', cell: ({ row }) => row.original.name ?? '-' }),
    accessor('agent', {
      header: 'Agent',
      cell: ({ row }) => (
        <Text className="truncate" style={{ maxWidth: 240 }} kind="body/regular/md">
          {row.original.agent || '-'}
        </Text>
      ),
    }),
    accessor('status', {
      header: 'Status',
      size: 125,
      meta: {
        filter: { type: 'single-select' as const, label: 'Status', options: STATUS_FILTER_OPTIONS },
      },
      cell: ({ row }) => {
        if (!row.original.status) {
          return null;
        }
        const badge = <StatusBadge status={runDisplayStatus(row.original) ?? row.original.status} statusConfig={RUN_STATUS_CONFIG} />;
        // Surface the classified failure cause on hover for a failed run.
        return row.original.status === 'failed' && row.original.error_message ? (
          <span title={row.original.error_message}>{badge}</span>
        ) : (
          badge
        );
      },
    }),
    accessor('created_at', {
      id: 'created_at',
      header: 'Started',
      enableSorting: true,
      size: 160,
      cell: ({ row }) =>
        row.original.created_at ? <RelativeTime datetime={row.original.created_at} /> : null,
    }),
    rowActionsColumn({
      size: 70,
      cell: ({ row }) => {
        const jobId = row.original.job_id;
        return (
          <QuickActionsMenuRoot
            actions={[]}
            cancelAction={
              row.original.status === 'running' && jobId
                ? { onSelect: () => setToCancel({ name: row.original.name ?? 'unnamed', jobId }) }
                : undefined
            }
            deleteAction={{ onSelect: () => setToDelete(row.original) }}
          />
        );
      },
    }),
  ];

  return (
    <>
      <StudioDataView<AgentHardenerRunWithId>
        dataViewState={dataViewState}
        searchField="agent"
        makeColumns={makeColumns}
        onRowClick={(row) => row.name && navigate(getAgentHardenerRunDetailsRoute(workspace, row.name))}
        attributes={{
          DataViewSearchBar: { placeholder: 'Search by agent...' },
          DataViewRoot: {
            data: runs,
            totalCount: totalResults,
            requestStatus: isLoading && !runsResponse ? 'loading' : undefined,
          },
          DataViewTableContent: {
            renderEmptyState: () => (
              <TableEmptyState
                header="No war-game runs yet"
                emptyMessage="Agent Hardener runs appear here once you harden an agent from the CLI or a submitted job."
              />
            ),
          },
        }}
      />
      {toCancel && (
        <CancelConfirmationModal
          onNotify={notify}
          open
          onClose={() => setToCancel(null)}
          entity="run"
          id={toCancel.name}
          description={CANCEL_JOB_DESCRIPTION}
          onCancel={async () => {
            await rethrowApiError('Failed to cancel the run job', () =>
              cancelRunJob({ workspace, name: toCancel.jobId })
            );
            toast.success('Run job cancelled.');
            invalidateRuns();
          }}
        />
      )}
      {toDelete && (
        <DeleteConfirmationModal
          onNotify={notify}
          open
          onClose={() => setToDelete(null)}
          entity="run"
          ids={[toDelete.name ?? 'unnamed']}
          description="The run record and its platform job are deleted and can't be restored."
          onDelete={async () => {
            if (!toDelete.name) {
              return false;
            }
            await deleteRunWithJob(workspace, { name: toDelete.name, job_id: toDelete.job_id });
            invalidateRuns();
            return true;
          }}
        />
      )}
    </>
  );
};
