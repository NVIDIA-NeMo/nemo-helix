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
        if (next === 'spans') params.set(VIEW_SEARCH_PARAM, 'spans');
        const shared = decodeColumnFiltersParam(prev.get(FILTERS_SEARCH_PARAM)).filter(
          ({ id }) => id === 'started_at' || id === 'status'
        );
        if (shared.length) params.set(FILTERS_SEARCH_PARAM, encodeColumnFiltersParam(shared));
        return params;
      },
      { replace: true }
    );

  return (
    <Flex direction="col" gap="4" className="h-full">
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
        <Button kind="secondary" onClick={onImportTraces} disabled={!agentName}>
          Import traces
        </Button>
      </Flex>
      {view === 'spans' ? (
        <IntakeSpansTable workspace={workspace} agentName={agentName} />
      ) : (
        <IntakeTracesTable workspace={workspace} agentName={agentName} />
      )}
    </Flex>
  );
};
