// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import type { FilterOperators, WithFilterOperators } from '@nemo/common/src/api/filterOperators';
import { StudioDataView } from '@nemo/common/src/components/DataView/StudioDataView';
import { DeleteConfirmationModal } from '@nemo/common/src/components/DeleteConfirmationModal';
import { EntityEmptyState } from '@nemo/common/src/components/EntityEmptyState';
import { QuickActionsMenuRoot } from '@nemo/common/src/components/QuickActionsMenu/QuickActionsMenuRoot';
import { RelativeTime } from '@nemo/common/src/components/RelativeTime';
import { StatusBadge } from '@nemo/common/src/components/StatusBadge';
import { JOB_POLLING_INTERVAL_MS } from '@nemo/common/src/constants';
import { useRowNavigation } from '@nemo/common/src/hooks/useRowNavigation';
import { useStudioDataViewState } from '@nemo/common/src/hooks/useStudioDataViewState';
import {
  getAgentOptimizationListRunStrategyJobsQueryKey,
  useAgentOptimizationDeleteRunStrategyJob,
  useAgentOptimizationListRunStrategyJobs,
} from '@nemo/sdk/generated/agent-optimization/agent-optimization';
import type {
  RunStrategyJob,
  RunStrategyJobsListFilter,
} from '@nemo/sdk/generated/agent-optimization/schema';
import { Banner, Text } from '@nvidia/foundations-react-core';
import { deleteStudioBundleFileset } from '@studio/api/agents/useLaunchOptimizeStudy';
import { useWorkspaceFromPath } from '@studio/hooks/useWorkspaceFromPath';
import { getAgentOptimizationDetailRoute } from '@studio/routes/utils';
import { keepPreviousData, useQueryClient } from '@tanstack/react-query';
import { type ComponentProps, type FC, useCallback, useState } from 'react';

/** Statuses that will not change again, so polling can stop. */
const TERMINAL_STATUSES = new Set(['completed', 'error', 'cancelled']);

type OptimizeJobsFilterInput = WithFilterOperators<Omit<RunStrategyJobsListFilter, 'spec'>> & {
  'spec.agent'?: FilterOperators<string>;
};

/**
 * Scope the list to one agent, optionally narrowed by a name search.
 */
const agentJobsFilter = (
  workspace: string,
  agent: string,
  search: string
): RunStrategyJobsListFilter => {
  const filter: OptimizeJobsFilterInput = {
    'spec.agent': { $in: [agent, `${workspace}/${agent}`] },
  };
  if (search) {
    filter.name = { $like: `%${search}%` };
  }
  return JSON.stringify(filter) as unknown as RunStrategyJobsListFilter;
};

interface OptimizeJobsTableProps {
  agentName?: string;
  onOptimize?: () => void;
}

/**
 * Optimization studies (`agent-optimization.run-strategy`) for one agent.
 *
 * Filtering, search and paging all run on the server: `RunStrategyJobsListFilter` accepts a path into
 * the job's spec, so `spec.agent` scopes the list to this agent (see {@link agentJobsFilter}).
 *
 * One backend gap still shapes the columns: the optimize job never writes `status_details`, and
 * trial counts and best scores live in job results, which would cost one request per row. So there
 * is no Trials or Best result column, even though the design calls for both — those need the job to
 * publish a study summary first.
 */
export const OptimizeJobsTable: FC<OptimizeJobsTableProps> = ({ agentName, onOptimize }) => {
  const workspace = useWorkspaceFromPath();
  const openRow = useRowNavigation();
  const dataViewState = useStudioDataViewState({
    defaultSort: [{ id: 'created_at', desc: true }],
  });

  const searchText = dataViewState.debouncedSearchBar.trim();
  const { pageIndex, pageSize } = dataViewState.pagination.state;

  const { data, isPending, error } = useAgentOptimizationListRunStrategyJobs(
    workspace,
    {
      page: pageIndex + 1,
      page_size: pageSize,
      sort: '-created_at',
      filter: agentJobsFilter(workspace, agentName ?? '', searchText),
    },
    {
      query: {
        enabled: !!workspace && !!agentName,
        placeholderData: keepPreviousData,
        refetchInterval: (query) => {
          const live = (query.state.data?.data ?? []).some(
            (job) => !TERMINAL_STATUSES.has(job.status ?? '')
          );
          return live ? JOB_POLLING_INTERVAL_MS : false;
        },
      },
    }
  );

  const resetFilters = useCallback(() => dataViewState.resetFilters(), [dataViewState]);

  const queryClient = useQueryClient();
  const [deleteTarget, setDeleteTarget] = useState<RunStrategyJob | null>(null);
  const { mutateAsync: deleteStudy } = useAgentOptimizationDeleteRunStrategyJob({
    mutation: {
      onSuccess: () =>
        queryClient.invalidateQueries({
          queryKey: getAgentOptimizationListRunStrategyJobsQueryKey(workspace),
        }),
    },
  });

  const makeColumns = useCallback<
    ComponentProps<typeof StudioDataView<RunStrategyJob>>['makeColumns']
  >(
    ({ accessor }, { rowActionsColumn }) => [
      accessor('name', {
        header: 'Name',
        cell: ({ row }) => <Text title={row.original.name}>{row.original.name}</Text>,
      }),
      accessor((row) => row.spec?.optimize_config, {
        id: 'optimize_config',
        header: 'Config',
        cell: ({ row }) => (
          <Text className="text-secondary max-w-[280px] truncate" kind="body/regular/sm">
            {row.original.spec?.optimize_config ?? '—'}
          </Text>
        ),
      }),
      accessor('status', {
        header: 'Status',
        size: 125,
        cell: ({ row }) =>
          row.original.status ? <StatusBadge status={row.original.status} /> : null,
      }),
      accessor('created_at', {
        id: 'created_at',
        header: 'Created',
        size: 150,
        cell: ({ row }) =>
          row.original.created_at ? <RelativeTime datetime={row.original.created_at} /> : null,
      }),
      rowActionsColumn({
        size: 70,
        enableResizing: false,
        cell: ({ row: { original: job } }) => (
          <QuickActionsMenuRoot
            actions={[]}
            deleteAction={{
              // The jobs service refuses to delete a study that has not finished.
              disabled: !TERMINAL_STATUSES.has(job.status ?? ''),
              disabledReason: 'Only finished studies can be deleted.',
              onSelect: () => setDeleteTarget(job),
            }}
          />
        ),
      }),
    ],
    []
  );

  return (
    <>
      {error && (
        <Banner kind="inline" status="error">
          {error instanceof Error ? error.message : 'Could not load optimization studies.'}
        </Banner>
      )}

      <StudioDataView<RunStrategyJob>
        dataViewState={dataViewState}
        searchField="name"
        makeColumns={makeColumns}
        onRowClick={(row, _index, event) =>
          openRow(event, getAgentOptimizationDetailRoute(workspace, row.name))
        }
        attributes={{
          DataViewSearchBar: { placeholder: 'Search by name...' },
          DataViewRoot: {
            data: data?.data ?? [],
            totalCount: data?.pagination?.total_results ?? 0,
            requestStatus: isPending && !!agentName ? 'loading' : undefined,
          },
          DataViewTableContent: {
            renderEmptyState: () =>
              searchText ? (
                <EntityEmptyState
                  entity="agentOptimizations"
                  variant="no-results"
                  onClearFilters={resetFilters}
                />
              ) : (
                <EntityEmptyState
                  entity="agentOptimizations"
                  variant="first-use"
                  workspace={workspace}
                  params={{ 'agent-name': agentName }}
                  onCreate={onOptimize}
                />
              ),
          },
        }}
      />

      {deleteTarget ? (
        <DeleteConfirmationModal
          open
          entity="optimization study"
          entityPlural="optimization studies"
          ids={[deleteTarget.name]}
          description="Its trial results are deleted too, and neither can be restored."
          onDelete={async () => {
            // Bundle first: the study is the only record of its fileset name, so a cleanup that
            // failed after the study was gone would orphan the bundle with nothing to retry from.
            // Either failure throws, so the modal reports it instead of claiming success.
            await deleteStudioBundleFileset(workspace, deleteTarget);
            await deleteStudy({ workspace, name: deleteTarget.name });
            return true;
          }}
          onClose={() => setDeleteTarget(null)}
        />
      ) : null}
    </>
  );
};
