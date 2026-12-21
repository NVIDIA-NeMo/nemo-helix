// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import type { Agent } from '@nemo/sdk/generated/agents/schema/Agent';
import { SegmentedControl, Stack } from '@nvidia/foundations-react-core';
import { useLatestAnalysisRun } from '@studio/api/useLatestAnalysisRun';
import { InsightsTable } from '@studio/components/InsightsTable';
import { AnalysisJobsTable } from '@studio/routes/agents/AgentDetailRoute/analysis/AnalysisJobsTable';
import { InsightsSummaryTiles } from '@studio/routes/agents/AgentDetailRoute/analysis/InsightsSummaryTiles';
import {
  InsightsView,
  isInsightsView,
  TAB_SEARCH_PARAM,
  VIEW_SEARCH_PARAM,
} from '@studio/routes/agents/AgentDetailRoute/tabs';
import type { FC } from 'react';
import { useSearchParams } from 'react-router';

interface InsightsTabProps {
  workspace: string;
  agentName?: string;
  agent?: Agent;
}

/** The agent's insights and the analysis runs that produced them. */
export const InsightsTab: FC<InsightsTabProps> = ({ workspace, agentName, agent }) => {
  const ws = agent?.workspace ?? workspace;
  const name = agent?.name ?? agentName;
  const [searchParams, setSearchParams] = useSearchParams();
  const viewParam = searchParams.get(VIEW_SEARCH_PARAM);
  const view = isInsightsView(viewParam) ? viewParam : InsightsView.Insights;
  useLatestAnalysisRun(ws, name);

  if (!name) {
    return null;
  }

  // Replacing the params drops the other table's page and sort, which share the same keys.
  const setView = (next: string) => {
    setSearchParams(
      { [TAB_SEARCH_PARAM]: 'insights', [VIEW_SEARCH_PARAM]: next },
      { replace: true }
    );
  };

  return (
    <Stack gap="density-lg" className="h-full w-full">
      <InsightsSummaryTiles workspace={ws} agent={name} />
      <SegmentedControl
        aria-label="Insights view"
        className="self-start"
        value={view}
        onValueChange={setView}
        items={[
          { value: InsightsView.Insights, children: 'Insights' },
          { value: InsightsView.Jobs, children: 'Jobs' },
        ]}
      />
      <Stack className="min-h-[360px] min-w-0 flex-1">
        {view === InsightsView.Jobs ? (
          <AnalysisJobsTable workspace={ws} agent={name} />
        ) : (
          <InsightsTable workspace={ws} agent={name} />
        )}
      </Stack>
    </Stack>
  );
};
