// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { StatTile, type StatTileDiagnosticProps } from '@nemo/common/src/components/StatTile/index';
import { useCompassListInsights } from '@nemo/sdk/generated/compass/compass-insights';
import { InsightStatus } from '@nemo/sdk/generated/compass/schema';
import { Grid } from '@nvidia/foundations-react-core';
import { useAnalysisConfig } from '@studio/routes/agents/AgentDetailRoute/analysis/useAnalysisConfig';
import type { FC } from 'react';

interface InsightsSummaryTilesProps {
  workspace: string;
  agent: string;
}

const COUNT_ONLY = { page_size: 1, include_experiment_count: false };

const useInsightCount = (workspace: string, agent: string, status?: InsightStatus) => {
  const { data } = useCompassListInsights(workspace, {
    ...COUNT_ONLY,
    agent,
    ...(status ? { status } : {}),
  });
  return data?.pagination?.total_results;
};

const periodicTile = ({
  isLoading,
  loadFailed,
  notFound,
  enabled,
}: {
  isLoading: boolean;
  loadFailed: boolean;
  notFound: boolean;
  enabled?: boolean;
}): Pick<StatTileDiagnosticProps, 'value' | 'trailingLabel'> => {
  if (isLoading) {
    return { value: '—' };
  }
  if (loadFailed) {
    return { value: '—', trailingLabel: "Couldn't load settings" };
  }
  if (notFound) {
    return { value: 'Off', trailingLabel: 'Not set up' };
  }
  return { value: enabled ? 'On' : 'Off' };
};

export const InsightsSummaryTiles: FC<InsightsSummaryTilesProps> = ({ workspace, agent }) => {
  const total = useInsightCount(workspace, agent);
  const open = useInsightCount(workspace, agent, InsightStatus.open);
  const { config, isLoading, loadFailed, notFound } = useAnalysisConfig(workspace, agent);

  const tiles: StatTileDiagnosticProps[] = [
    { label: 'Insights', value: total ?? '—' },
    { label: 'Open insights', value: open ?? '—' },
    {
      label: 'Periodic analysis',
      ...periodicTile({ isLoading, loadFailed, notFound, enabled: config?.enabled }),
    },
  ];

  return (
    <Grid cols={{ base: 1, md: 3 }} gap="density-lg">
      {tiles.map((tile) => (
        <StatTile key={tile.label} {...tile} variant="metric" className="bg-surface-raised" />
      ))}
    </Grid>
  );
};
