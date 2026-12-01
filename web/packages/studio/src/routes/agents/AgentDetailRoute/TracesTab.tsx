// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { Button, Flex, SegmentedControl } from '@nvidia/foundations-react-core';
import { IntakeSpansTable } from '@studio/components/IntakeLists/IntakeSpansTable';
import { IntakeTracesTable } from '@studio/components/IntakeLists/IntakeTracesTable';
import {
  TAB_SEARCH_PARAM,
  VIEW_SEARCH_PARAM,
} from '@studio/routes/agents/AgentDetailRoute/tabs';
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

  const setView = (next: string) =>
    setSearchParams(
      next === 'spans'
        ? { [TAB_SEARCH_PARAM]: 'traces', [VIEW_SEARCH_PARAM]: 'spans' }
        : { [TAB_SEARCH_PARAM]: 'traces' },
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
