// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { getErrorMessage } from '@nemo/common/src/api/common/utils';
import { type FilterTree, jsonFilter } from '@nemo/common/src/api/filterOperators';
import {
  type DatetimeFilterValue,
  dateTimeFilter,
} from '@nemo/common/src/components/DataView/dateTimeFilter';
import {
  ROW_ACTIONS_COLUMN_SIZE,
  StudioDataView,
} from '@nemo/common/src/components/DataView/StudioDataView';
import { EntityEmptyState } from '@nemo/common/src/components/EntityEmptyState';
import { ErrorPanel } from '@nemo/common/src/components/ErrorPanel';
import { Link } from '@nemo/common/src/components/PrefetchLink';
import { QuickActionsMenuRoot } from '@nemo/common/src/components/QuickActionsMenu/QuickActionsMenuRoot';
import { RelativeTime } from '@nemo/common/src/components/RelativeTime';
import { JOB_POLLING_INTERVAL_LONG } from '@nemo/common/src/constants';
import { useStudioDataViewState } from '@nemo/common/src/hooks/useStudioDataViewState';
import { useToast } from '@nemo/common/src/providers/toast/useToast';
import { getSortParamWithWhitelist } from '@nemo/common/src/utils/query';
import {
  getAgentsListSchedulesQueryKey,
  useAgentsListSchedules,
  useAgentsPauseSchedule,
  useAgentsResumeSchedule,
  useAgentsRunSchedule,
} from '@nemo/sdk/generated/agents/agent-schedules';
import type { AgentSchedule } from '@nemo/sdk/generated/agents/schema/AgentSchedule';
import type { ScheduleFilter } from '@nemo/sdk/generated/agents/schema/ScheduleFilter';
import { Anchor, Badge, Text, Tooltip } from '@nvidia/foundations-react-core';
import { getAgentDetailRoute, getWorkspaceJobDetailRoute } from '@studio/routes/utils';
import { keepPreviousData, useQueryClient } from '@tanstack/react-query';
import { type ComponentProps, type FC, type ReactNode, useCallback } from 'react';
import { useNavigate } from 'react-router';

interface AgentSchedulesDataViewProps {
  workspace: string;
  agentName?: string;
  getRunsSearch: (schedule: string) => string;
  toolbarSlotStart?: ReactNode;
}

const SORTABLE_FIELDS = ['name', 'created_at'] as const;
const DEFAULT_SORT = '-created_at';

type ScheduleStatus = 'active' | 'paused';

interface ScheduleFilters {
  agent: string;
  status: ScheduleStatus;
  next_run_at: DatetimeFilterValue;
  last_run_at: DatetimeFilterValue;
  created_at: DatetimeFilterValue;
}

const STATUS_LABELS: Record<ScheduleStatus, string> = { active: 'Active', paused: 'Paused' };

const getStatus = ({ paused }: AgentSchedule): ScheduleStatus => (paused ? 'paused' : 'active');

const scheduleFilter = (
  { agent, status, next_run_at, last_run_at, created_at }: Partial<ScheduleFilters>,
  name?: string,
  agentRef?: string
): ScheduleFilter | undefined => {
  const conditions: FilterTree<ScheduleFilter>[] = [];
  if (name) {
    conditions.push({ name: { $like: name } });
  }
  if (agentRef) {
    conditions.push({ agent: { $eq: agentRef } });
  } else if (agent) {
    conditions.push({ agent: { $like: agent } });
  }
  if (status) {
    conditions.push({ paused: { $eq: status === 'paused' } });
  }
  if (next_run_at) {
    conditions.push({ next_run_at }, { paused: { $eq: false } });
  }
  if (last_run_at) {
    conditions.push({ last_run_at });
  }
  if (created_at) {
    conditions.push({ created_at });
  }
  return conditions.length ? jsonFilter<ScheduleFilter>({ $and: conditions }) : undefined;
};

const LastScheduledRun: FC<{ schedule: AgentSchedule }> = ({ schedule }) => {
  if (schedule.last_error) {
    return (
      <Tooltip slotContent={schedule.last_error}>
        <Badge color="red" kind="outline" tabIndex={0}>
          Not submitted
        </Badge>
      </Tooltip>
    );
  }
  if (!schedule.last_job || !schedule.last_run_at) {
    return <Text>-</Text>;
  }
  return (
    <Anchor asChild>
      <Link
        to={getWorkspaceJobDetailRoute(schedule.workspace, schedule.last_job)}
        aria-label={`Last scheduled run: ${schedule.last_job}`}
      >
        <RelativeTime datetime={schedule.last_run_at} focusableForTooltip={false} />
      </Link>
    </Anchor>
  );
};

export const AgentSchedulesDataView: FC<AgentSchedulesDataViewProps> = ({
  workspace,
  agentName,
  getRunsSearch,
  toolbarSlotStart,
}) => {
  const navigate = useNavigate();
  const dataViewState = useStudioDataViewState<ScheduleFilters>({
    defaultSort: [{ id: 'created_at', desc: true }],
  });

  const toast = useToast();
  const { mutate: runSchedule } = useAgentsRunSchedule({
    mutation: {
      onSuccess: ({ job }, { workspace, name }) =>
        toast.success(
          <>
            Started a run of {name}.{' '}
            <Anchor asChild>
              <Link to={getWorkspaceJobDetailRoute(workspace, job)}>View job</Link>
            </Anchor>
          </>
        ),
      onError: (error, { name }) => toast.error(`Could not run ${name}: ${getErrorMessage(error)}`),
    },
  });

  const queryClient = useQueryClient();
  const refreshSchedules = (workspace: string) =>
    queryClient.invalidateQueries({ queryKey: getAgentsListSchedulesQueryKey(workspace) });
  const { mutate: pauseSchedule } = useAgentsPauseSchedule({
    mutation: {
      onSuccess: (_, { workspace, name }) => {
        toast.success(`Paused ${name}.`);
        return refreshSchedules(workspace);
      },
      onError: (error, { name }) =>
        toast.error(`Could not pause ${name}: ${getErrorMessage(error)}`),
    },
  });
  const { mutate: resumeSchedule } = useAgentsResumeSchedule({
    mutation: {
      onSuccess: (_, { workspace, name }) => {
        toast.success(`Resumed ${name}.`);
        return refreshSchedules(workspace);
      },
      onError: (error, { name }) =>
        toast.error(`Could not resume ${name}: ${getErrorMessage(error)}`),
    },
  });

  const { data, isFetching, isPlaceholderData, isLoading, error } = useAgentsListSchedules(
    workspace,
    {
      page: dataViewState.pagination.state.pageIndex + 1,
      page_size: dataViewState.pagination.state.pageSize,
      sort: getSortParamWithWhitelist(dataViewState.sorting.state, SORTABLE_FIELDS, DEFAULT_SORT),
      filter: scheduleFilter(
        dataViewState.apiFilter.filter ?? {},
        dataViewState.apiFilter.searchText,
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

  const makeColumns: ComponentProps<typeof StudioDataView<AgentSchedule>>['makeColumns'] =
    useCallback(
      ({ accessor }, { rowActionsColumn }) => [
        accessor('name', { header: 'Name', enableSorting: true, size: 180 }),
        ...(agentName
          ? []
          : [
              accessor('agent', {
                header: 'Agent',
                enableSorting: false,
                size: 160,
                meta: {
                  filter: { type: 'text', label: 'Agent', placeholder: 'Filter by agent name' },
                },
                cell({ row }) {
                  const [agentWorkspace, name] = row.original.agent.split('/');
                  return (
                    <Anchor asChild>
                      <Link to={getAgentDetailRoute(agentWorkspace, name)}>{name}</Link>
                    </Anchor>
                  );
                },
              }),
            ]),
        accessor(getStatus, {
          id: 'status',
          header: 'Status',
          enableSorting: false,
          size: 100,
          meta: {
            filter: {
              type: 'single-select' as const,
              label: 'Status',
              options: Object.entries(STATUS_LABELS).map(([value, label]) => ({ value, label })),
            },
          },
          cell: ({ row }) => (
            <Badge color={row.original.paused ? 'gray' : 'green'} kind="outline">
              {STATUS_LABELS[getStatus(row.original)]}
            </Badge>
          ),
        }),
        accessor('cron', {
          header: 'Schedule (UTC)',
          enableSorting: false,
          size: 140,
          cell: ({ row }) => <Text kind="mono/md">{row.original.cron}</Text>,
        }),
        accessor('input', {
          header: 'Input',
          enableSorting: false,
          cell: ({ row }) => (
            <Text className="truncate" title={row.original.input ?? undefined}>
              {row.original.input ?? 'Agent default'}
            </Text>
          ),
        }),
        accessor('next_run_at', {
          header: 'Next run',
          enableSorting: false,
          size: 140,
          meta: { filter: dateTimeFilter('Next run') },
          cell: ({ row }) =>
            row.original.paused ? (
              <Text>-</Text>
            ) : (
              <RelativeTime datetime={row.original.next_run_at} />
            ),
        }),
        accessor('last_run_at', {
          header: 'Last scheduled run',
          enableSorting: false,
          size: 140,
          meta: { filter: dateTimeFilter('Last scheduled run') },
          cell: ({ row }) => <LastScheduledRun schedule={row.original} />,
        }),
        accessor('created_at', {
          header: 'Created',
          enableSorting: true,
          size: 140,
          meta: { filter: dateTimeFilter('Created') },
          cell: ({ row }) => <RelativeTime datetime={row.original.created_at} />,
        }),
        rowActionsColumn({
          size: ROW_ACTIONS_COLUMN_SIZE,
          enableResizing: false,
          cell: ({ row: { original: schedule } }) => (
            <QuickActionsMenuRoot
              actions={[
                {
                  label: 'View runs',
                  onSelect: () => navigate(getRunsSearch(schedule.name ?? '')),
                },
                {
                  label: 'Run now',
                  onSelect: () =>
                    runSchedule({ workspace: schedule.workspace, name: schedule.name ?? '' }),
                },
                {
                  label: schedule.paused ? 'Resume' : 'Pause',
                  onSelect: () => {
                    const setState = schedule.paused ? resumeSchedule : pauseSchedule;
                    setState({ workspace: schedule.workspace, name: schedule.name ?? '' });
                  },
                },
              ]}
            />
          ),
        }),
      ],
      [agentName, getRunsSearch, navigate, pauseSchedule, resumeSchedule, runSchedule]
    );

  const showLoading = isLoading || (isFetching && isPlaceholderData);
  const loadingStatus = showLoading ? 'loading' : undefined;

  return (
    <StudioDataView
      dataViewState={dataViewState}
      searchField="name"
      toolbarSlotStart={toolbarSlotStart}
      makeColumns={makeColumns}
      attributes={{
        DataViewRoot: {
          data: data?.data,
          totalCount: data?.pagination?.total_results,
          requestStatus: error ? 'error' : loadingStatus,
        },
        DataViewSearchBar: { placeholder: 'Search schedules...' },
        DataViewTableContent: {
          renderEmptyState: ({ hasFiltersApplied }) =>
            hasFiltersApplied ? (
              <EntityEmptyState
                entity="agentSchedules"
                variant="no-results"
                onClearFilters={dataViewState.resetFilters}
              />
            ) : (
              <EntityEmptyState entity="agentSchedules" variant="first-use" />
            ),
          renderErrorState: () => (
            <ErrorPanel
              errorMessage={getErrorMessage(error ?? new Error('Failed to fetch schedules'))}
            />
          ),
        },
      }}
    />
  );
};
