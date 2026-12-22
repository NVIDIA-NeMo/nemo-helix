// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import {
  decodeColumnFiltersParam,
  encodeColumnFiltersParam,
  FILTERS_SEARCH_PARAM,
} from '@nemo/common/src/hooks/useStudioDataViewState/columnFiltersParam';
import type { AgentDeployment } from '@nemo/sdk/generated/agents/schema/AgentDeployment';
import { Button, Flex, SegmentedControl } from '@nvidia/foundations-react-core';
import { IntakeSpansTable } from '@studio/components/IntakeLists/IntakeSpansTable';
import { IntakeTracesTable } from '@studio/components/IntakeLists/IntakeTracesTable';
import { AgentSessionsTable } from '@studio/routes/agents/AgentDetailRoute/sessions/AgentSessionsTable';
import { TAB_SEARCH_PARAM, VIEW_SEARCH_PARAM } from '@studio/routes/agents/AgentDetailRoute/tabs';
import type { FC, ReactNode } from 'react';
import { useSearchParams } from 'react-router';

/** Where the table portals its Columns and filter controls, so they share the view toggle's row. */
const TOOLBAR_PORTAL_ID = 'traces-tab-toolbar';

interface TracesTabProps {
  workspace: string;
  agentName?: string;
  deployment?: AgentDeployment;
  onImportTraces: () => void;
}

const VIEWS = ['traces', 'spans', 'sessions'] as const;
type TracesView = (typeof VIEWS)[number];

const isTracesView = (value: string | null): value is TracesView =>
  VIEWS.some((view) => view === value);

/** The agent's traces, spans (`?view=spans`) or chat sessions (`?view=sessions`); absent means traces. */
export const TracesTab: FC<TracesTabProps> = ({
  workspace,
  agentName,
  deployment,
  onImportTraces,
}) => {
  const [searchParams, setSearchParams] = useSearchParams();
  const viewParam = searchParams.get(VIEW_SEARCH_PARAM);
  const view: TracesView = isTracesView(viewParam) ? viewParam : 'traces';

  // Only these filters mean the same thing on both lists; the rest (and page/sort/search) reset.
  const setView = (next: string) =>
    setSearchParams(
      (prev) => {
        const params = new URLSearchParams();
        params.set(TAB_SEARCH_PARAM, 'traces');
        if (next !== 'traces') {
          params.set(VIEW_SEARCH_PARAM, next);
        }
        const prevFilters = prev.get(FILTERS_SEARCH_PARAM);
        if (
          prevFilters !== null &&
          next !== 'sessions' &&
          prev.get(VIEW_SEARCH_PARAM) !== 'sessions'
        ) {
          const shared = decodeColumnFiltersParam(prevFilters).filter(
            ({ id }) => id === 'started_at' || id === 'status'
          );
          params.set(FILTERS_SEARCH_PARAM, shared.length ? encodeColumnFiltersParam(shared) : '');
        }
        return params;
      },
      { replace: true }
    );

  const content: Record<TracesView, ReactNode> = {
    traces: (
      <IntakeTracesTable
        workspace={workspace}
        agentName={agentName}
        slotEndPortalTargetId={TOOLBAR_PORTAL_ID}
      />
    ),
    spans: (
      <IntakeSpansTable
        workspace={workspace}
        agentName={agentName}
        slotEndPortalTargetId={TOOLBAR_PORTAL_ID}
      />
    ),
    sessions: agentName && (
      <AgentSessionsTable
        workspace={workspace}
        agentName={agentName}
        deployment={deployment}
        slotEndPortalTargetId={TOOLBAR_PORTAL_ID}
      />
    ),
  };

  return (
    <Flex direction="col" gap="4" className="h-full w-full">
      <Flex justify="between" align="center">
        <SegmentedControl
          size="small"
          value={view}
          onValueChange={setView}
          items={[
            { value: 'traces', children: 'Traces' },
            { value: 'spans', children: 'Spans' },
            { value: 'sessions', children: 'Sessions' },
          ]}
        />
        <Flex align="center" gap="3">
          <Flex id={TOOLBAR_PORTAL_ID} align="center" gap="3" />
          <Button kind="secondary" onClick={onImportTraces} disabled={!agentName}>
            Import traces
          </Button>
        </Flex>
      </Flex>
      {content[view]}
    </Flex>
  );
};
