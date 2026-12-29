// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { getErrorMessage } from '@nemo/common/src/api/common/utils';
import { jsonFilter } from '@nemo/common/src/api/filterOperators';
import { StudioDataView } from '@nemo/common/src/components/DataView/StudioDataView';
import { EntityEmptyState } from '@nemo/common/src/components/EntityEmptyState';
import { ErrorPanel } from '@nemo/common/src/components/ErrorPanel';
import { Link } from '@nemo/common/src/components/PrefetchLink';
import { RelativeTime } from '@nemo/common/src/components/RelativeTime';
import { StatusBadge } from '@nemo/common/src/components/StatusBadge';
import { JOB_POLLING_INTERVAL_LONG } from '@nemo/common/src/constants';
import { useRowLinks } from '@nemo/common/src/hooks/useRowNavigation';
import { useStudioDataViewState } from '@nemo/common/src/hooks/useStudioDataViewState';
import { getSortParamWithWhitelist } from '@nemo/common/src/utils/query';
import { useAgentsListExecuteJobs } from '@nemo/sdk/generated/agents/agents';
import {
  type ExecuteJob,
  ExecuteJobScheduleTrigger,
  type ExecuteJobsListFilter,
  ExecuteJobsSortField,
} from '@nemo/sdk/generated/agents/schema';
import type { HelixJobStatus } from '@nemo/sdk/generated/platform/schema/HelixJobStatus';
import { Anchor, Text } from '@nvidia/foundations-react-core';
import { STATUS_FILTER_OPTIONS } from '@studio/constants/platformJobs';
import { getAgentDetailRoute, getWorkspaceJobDetailRoute } from '@studio/routes/utils';
import { keepPreviousData } from '@tanstack/react-query';
import type { ComponentProps, FC, ReactNode } from 'react';

export const SCHEDULE_FILTER_ID = 'schedule';

interface AgentScheduleRunsDataViewProps {
  workspace: string;
  agentName?: string;
  toolbarSlotStart?: ReactNode;
}

interface RunFilters {
  [SCHEDULE_FILTER_ID]: string;
  trigger: ExecuteJobScheduleTrigger;
  status: HelixJobStatus;
}

type MakeRunColumns = ComponentProps<typeof StudioDataView<ExecuteJob>>['makeColumns'];

const TRIGGER_LABELS: Record<ExecuteJobScheduleTrigger, string> = {
  scheduled: 'Scheduled',
  manual: 'Run now',
};

const runFilter = (
  { schedule, trigger, status }: Partial<RunFilters>,
  agentRef?: string
): ExecuteJobsListFilter =>
  jsonFilter<ExecuteJobsListFilter>({
    'spec.request.schedule.trigger': {
      $in: trigger ? [trigger] : Object.values(ExecuteJobScheduleTrigger),
    },
    ...(schedule ? { 'spec.request.schedule.name': { $eq: schedule } } : {}),
    ...(agentRef ? { 'spec.agent_ref': { $eq: agentRef } } : {}),
    ...(status ? { status: { $eq: status } } : {}),
  });

const makeRunColumns =
  (showAgent: boolean): MakeRunColumns =>
  ({ accessor }) => [
    accessor('name', { header: 'Run', enableSorting: false, size: 260 }),
    accessor((job) => job.spec?.request.schedule?.name ?? '', {
      id: SCHEDULE_FILTER_ID,
      header: 'Schedule',
      enableSorting: false,
      size: 180,
      meta: {
        filter: { type: 'text', label: 'Schedule', placeholder: 'Filter by schedule name' },
      },
    }),
    ...(showAgent
      ? [
          accessor((job) => job.spec?.agent_ref ?? '', {
            id: 'agent',
            header: 'Agent',
            enableSorting: false,
            size: 160,
            cell({ getValue }) {
              const [workspace, name] = getValue().split('/');
              if (!name) {
                return <Text>-</Text>;
              }
              return (
                <Anchor asChild>
                  <Link to={getAgentDetailRoute(workspace, name)}>{name}</Link>
                </Anchor>
              );
            },
          }),
        ]
      : []),
    accessor((job) => job.spec?.request.schedule?.trigger ?? '', {
      id: 'trigger',
      header: 'Trigger',
      enableSorting: false,
      size: 120,
      meta: {
        filter: {
          type: 'single-select' as const,
          label: 'Trigger',
          options: Object.entries(TRIGGER_LABELS).map(([value, label]) => ({ value, label })),
        },
      },
      cell({ row }) {
        const trigger = row.original.spec?.request.schedule?.trigger;
        return <Text>{trigger ? TRIGGER_LABELS[trigger] : '-'}</Text>;
      },
    }),
    accessor('status', {
      header: 'Status',
      enableSorting: false,
      size: 140,
      meta: {
        filter: {
          type: 'single-select' as const,
          label: 'Status',
          options: STATUS_FILTER_OPTIONS,
        },
      },
      cell: ({ row }) => <StatusBadge status={row.original.status} />,
    }),
    accessor('created_at', {
      header: 'Submitted',
      enableSorting: true,
      size: 140,
      cell: ({ row }) => <RelativeTime datetime={row.original.created_at ?? ''} />,
    }),
  ];

const makeAllRunColumns = makeRunColumns(true);
const makeAgentRunColumns = makeRunColumns(false);

export const AgentScheduleRunsDataView: FC<AgentScheduleRunsDataViewProps> = ({
  workspace,
  agentName,
  toolbarSlotStart,
}) => {
  const rowLinks = useRowLinks((job: ExecuteJob) =>
    getWorkspaceJobDetailRoute(job.workspace ?? workspace, job.name)
  );
  const dataViewState = useStudioDataViewState<RunFilters>({
    defaultSort: [{ id: 'created_at', desc: true }],
  });

  const { data, isLoading, isPlaceholderData, error } = useAgentsListExecuteJobs(
    workspace,
    {
      page: dataViewState.pagination.state.pageIndex + 1,
      page_size: dataViewState.pagination.state.pageSize,
      sort: getSortParamWithWhitelist<ExecuteJobsSortField>(
        dataViewState.sorting.state,
        [ExecuteJobsSortField.created_at],
        ExecuteJobsSortField['-created_at']
      ),
      filter: runFilter(
        dataViewState.apiFilter.filter ?? {},
        agentName ? `${workspace}/${agentName}` : undefined
      ),
    },
    {
      query: {
        placeholderData: keepPreviousData,
        refetchInterval: JOB_POLLING_INTERVAL_LONG,
      },
    }
  );

  const loadingStatus = isLoading || isPlaceholderData ? 'loading' : undefined;

  return (
    <StudioDataView<ExecuteJob>
      dataViewState={dataViewState}
      toolbarSlotStart={toolbarSlotStart}
      makeColumns={agentName ? makeAgentRunColumns : makeAllRunColumns}
      {...rowLinks}
      attributes={{
        DataViewRoot: {
          data: data?.data,
          totalCount: data?.pagination?.total_results,
          requestStatus: error ? 'error' : loadingStatus,
        },
        DataViewTableContent: {
          renderEmptyState: ({ hasFiltersApplied }) =>
            hasFiltersApplied ? (
              <EntityEmptyState
                entity="agentScheduleRuns"
                variant="no-results"
                onClearFilters={dataViewState.resetFilters}
              />
            ) : (
              <EntityEmptyState entity="agentScheduleRuns" variant="first-use" />
            ),
          renderErrorState: () => (
            <ErrorPanel
              errorMessage={getErrorMessage(error ?? new Error('Failed to fetch runs'))}
            />
          ),
        },
      }}
    />
  );
};
