// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { getErrorMessage } from '@nemo/common/src/api/common/utils';
import { EntityEmptyState } from '@nemo/common/src/components/EntityEmptyState';
import { getDataViewEmptyStateVariant } from '@nemo/common/src/components/EntityEmptyState/getDataViewEmptyStateVariant';
import { ErrorMessage } from '@nemo/common/src/components/ErrorMessage';
import { RelativeTime } from '@nemo/common/src/components/RelativeTime';
import { StatusBadge, type StatusConfigEntry } from '@nemo/common/src/components/StatusBadge';
import { useRowLinks } from '@nemo/common/src/hooks/useRowNavigation';
import { useStudioDataViewState } from '@nemo/common/src/hooks/useStudioDataViewState';
import { useAgentsListSessions } from '@nemo/sdk/generated/agents/agent-sessions';
import type { AgentDeployment } from '@nemo/sdk/generated/agents/schema/AgentDeployment';
import type { AgentSession } from '@nemo/sdk/generated/agents/schema/AgentSession';
import type { SessionFilter } from '@nemo/sdk/generated/agents/schema/SessionFilter';
import { SessionStatus } from '@nemo/sdk/generated/agents/schema/SessionStatus';
import { Block, Text, Tooltip } from '@nvidia/foundations-react-core';
import {
  IntakeTelemetryDataView,
  type IntakeTelemetryDataViewProps,
} from '@studio/components/IntakeLists/IntakeTelemetryDataView';
import { getAgentSessionRoute } from '@studio/routes/utils';
import { keepPreviousData } from '@tanstack/react-query';
import type { FC, ReactNode } from 'react';

const SESSION_STATUS_CONFIG: Record<SessionStatus | 'idle', StatusConfigEntry> = {
  idle: { label: 'No messages', color: 'gray' },
  active: { label: 'Active', color: 'green' },
  expired: { label: 'Expired', color: 'gray' },
  closed: { label: 'Closed', color: 'gray' },
  lost: { label: 'Lost', color: 'red' },
};

const STATUS_FILTER_OPTIONS = Object.values(SessionStatus).map((value) => ({
  value,
  label: SESSION_STATUS_CONFIG[value].label,
}));

const DISABLED_ROW_CLASS =
  '[&_tbody_tr:has([data-disabled])]:cursor-default [&_tbody_tr:has([data-disabled])]:opacity-50';

const hasMessages = (session: AgentSession) => Boolean(session.first_active_at);

const DISABLED_REASON = 'No messages available.';

const sessionCell = (session: AgentSession, content: ReactNode) =>
  hasMessages(session) ? (
    content
  ) : (
    <Tooltip slotContent={DISABLED_REASON}>
      <Block data-disabled>{content}</Block>
    </Tooltip>
  );

const timeCell = (datetime: string | null | undefined) =>
  datetime ? <RelativeTime datetime={datetime} /> : '—';

const makeColumns: IntakeTelemetryDataViewProps<AgentSession>['makeColumns'] = ({ accessor }) => [
  accessor('name', {
    header: 'Session',
    cell: ({ row }) =>
      sessionCell(row.original, <Text>{row.original.name ?? row.original.session_uuid}</Text>),
  }),
  accessor('status', {
    header: 'Status',
    enableSorting: false,
    meta: {
      filter: { type: 'single-select', label: 'Status', options: STATUS_FILTER_OPTIONS },
    },
    cell: ({ row }) =>
      sessionCell(
        row.original,
        <StatusBadge
          status={
            row.original.status === 'active' && !hasMessages(row.original)
              ? 'idle'
              : row.original.status
          }
          statusConfig={SESSION_STATUS_CONFIG}
        />
      ),
  }),
  accessor('first_active_at', {
    header: 'Started',
    cell: ({ row }) => sessionCell(row.original, timeCell(row.original.first_active_at)),
  }),
  accessor('last_active_at', {
    header: 'Last active',
    cell: ({ row }) => sessionCell(row.original, timeCell(row.original.last_active_at)),
  }),
];

interface AgentSessionsTableProps {
  workspace: string;
  agentName: string;
  deployment?: AgentDeployment;
  slotEndPortalTargetId?: string;
}

export const AgentSessionsTable: FC<AgentSessionsTableProps> = ({
  workspace,
  agentName,
  deployment,
  slotEndPortalTargetId,
}) => {
  const dataViewState = useStudioDataViewState();
  const { pageIndex, pageSize } = dataViewState.pagination.state;
  const rowLinks = useRowLinks((row: AgentSession) =>
    hasMessages(row) ? getAgentSessionRoute(workspace, agentName, row.session_uuid) : undefined
  );
  const { data, error, isLoading, isPlaceholderData } = useAgentsListSessions(
    workspace,
    {
      filter: {
        ...(dataViewState.apiFilter.filter as SessionFilter | undefined),
        deployment_id: deployment?.id,
      },
      page: pageIndex + 1,
      page_size: pageSize,
    },
    { query: { enabled: !!deployment, placeholderData: keepPreviousData } }
  );

  if (error && !data) {
    return <ErrorMessage message={getErrorMessage(error)} />;
  }

  return (
    <IntakeTelemetryDataView<AgentSession>
      dataViewState={dataViewState}
      makeColumns={makeColumns}
      slotEndPortalTargetId={slotEndPortalTargetId}
      {...rowLinks}
      attributes={{
        DataViewRoot: {
          data: deployment ? (data?.data ?? []) : [],
          totalCount: data?.pagination?.total_results,
          requestStatus: isLoading || isPlaceholderData ? 'loading' : undefined,
        },
        DataViewTableContent: {
          className: DISABLED_ROW_CLASS,
          renderEmptyState: (state) => (
            <EntityEmptyState
              entity="agentSessions"
              workspace={workspace}
              {...getDataViewEmptyStateVariant(state, dataViewState.resetFilters)}
            />
          ),
        },
      }}
    />
  );
};
