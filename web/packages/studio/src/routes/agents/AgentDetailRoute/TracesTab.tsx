// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import {
  decodeColumnFiltersParam,
  encodeColumnFiltersParam,
  FILTERS_SEARCH_PARAM,
} from '@nemo/common/src/hooks/useStudioDataViewState/columnFiltersParam';
import { Button, Flex, SegmentedControl } from '@nvidia/foundations-react-core';
import { IntakeSpansTable } from '@studio/components/IntakeLists/IntakeSpansTable';
import { IntakeTracesTable } from '@studio/components/IntakeLists/IntakeTracesTable';
import { TAB_SEARCH_PARAM, VIEW_SEARCH_PARAM } from '@studio/routes/agents/AgentDetailRoute/tabs';
import type { FC } from 'react';
import { useSearchParams } from 'react-router';

/** Where the table portals its Columns and filter controls, so they share the view toggle's row. */
const TOOLBAR_PORTAL_ID = 'traces-tab-toolbar';

interface TracesTabProps {
  workspace: string;
  agentName?: string;
  onImportTraces: () => void;
}

/** The agent's own traces, or its spans with `?view=spans`; absent means traces. */
export const TracesTab: FC<TracesTabProps> = ({ workspace, agentName, onImportTraces }) => {
  const [searchParams, setSearchParams] = useSearchParams();
  const view = searchParams.get(VIEW_SEARCH_PARAM) === 'spans' ? 'spans' : 'traces';

  // Only these filters mean the same thing on both lists; the rest (and page/sort/search) reset.
  const setView = (next: string) =>
    setSearchParams(
      (prev) => {
        const params = new URLSearchParams();
        params.set(TAB_SEARCH_PARAM, 'traces');
        if (next === 'spans') {
          params.set(VIEW_SEARCH_PARAM, 'spans');
        }
        const prevFilters = prev.get(FILTERS_SEARCH_PARAM);
        // An empty param means the user cleared the default window, so keep it cleared.
        if (prevFilters === '') {
          params.set(FILTERS_SEARCH_PARAM, '');
          return params;
        }
        const shared = decodeColumnFiltersParam(prevFilters).filter(
          ({ id }) => id === 'started_at' || id === 'status'
        );
        if (shared.length) {
          params.set(FILTERS_SEARCH_PARAM, encodeColumnFiltersParam(shared));
        }
        return params;
      },
      { replace: true }
    );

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
          ]}
        />
        <Flex align="center" gap="3">
          <Flex id={TOOLBAR_PORTAL_ID} align="center" gap="3" />
          <Button kind="secondary" onClick={onImportTraces} disabled={!agentName}>
            Import traces
          </Button>
        </Flex>
      </Flex>
      {view === 'spans' ? (
        <IntakeSpansTable
          workspace={workspace}
          agentName={agentName}
          slotEndPortalTargetId={TOOLBAR_PORTAL_ID}
        />
      ) : (
        <IntakeTracesTable
          workspace={workspace}
          agentName={agentName}
          slotEndPortalTargetId={TOOLBAR_PORTAL_ID}
        />
      )}
    </Flex>
  );
};
