// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { StatTile } from '@nemo/common/src/components/StatTile';
import { ENTITY_ICONS } from '@nemo/common/src/constants/entityIcons';
import { Grid, Stack } from '@nvidia/foundations-react-core';
import {
  CUSTOMIZER_ENABLED,
  EVALS_ENABLED,
  EXPERIMENT_ENABLED,
} from '@studio/constants/environment';
import {
  getAgentsListRoute,
  getCustomizationJobListRoute,
  getEvaluationResultsRoute,
  getExperimentRoute,
} from '@studio/routes/utils';
import { ServicesDegradedBanner } from '@studio/routes/WorkspaceDashboardHomeRoute/ServicesDegradedBanner';
import {
  useDashboardStatCounts,
  type DashboardStatCount,
} from '@studio/routes/WorkspaceDashboardHomeRoute/useDashboardStatCounts';
import type { FC, ReactNode } from 'react';

export interface StatTileRowProps {
  workspace: string;
  /**
   * Each defaults to the live feature flag. Override in Storybook to preview
   * how the row degrades as individual sections are disabled.
   */
  agentsEnabled?: boolean;
  evalsEnabled?: boolean;
  experimentEnabled?: boolean;
  customizerEnabled?: boolean;
}

interface StatTileConfig {
  readonly key: string;
  readonly enabled: boolean;
  readonly label: string;
  readonly icon: ReactNode;
  readonly to: string;
  readonly count: DashboardStatCount;
}

const formatCount = ({ isLoading, isError, value }: DashboardStatCount) =>
  isLoading || isError ? '—' : String(value ?? 0);

// Tiles are ~200px wide by design (see the Figma spec); `grow` (the Grid
// default) stretches them to fill any leftover row width, so a disabled tile
// never leaves an empty trailing column at any screen size.
const TILE_MIN_WIDTH = '200px';

export const StatTileRow: FC<StatTileRowProps> = ({
  workspace,
  agentsEnabled = true,
  evalsEnabled = EVALS_ENABLED,
  experimentEnabled = EXPERIMENT_ENABLED,
  customizerEnabled = CUSTOMIZER_ENABLED,
}) => {
  const counts = useDashboardStatCounts(workspace, {
    agents: agentsEnabled,
    testCases: evalsEnabled,
    experiments: experimentEnabled,
    customModels: customizerEnabled,
  });

  const tiles: StatTileConfig[] = [
    {
      key: 'agents',
      enabled: agentsEnabled,
      label: 'Agents',
      icon: <ENTITY_ICONS.agents className="size-4" />,
      to: getAgentsListRoute(workspace),
      count: counts.agents,
    },
    {
      key: 'test-cases',
      enabled: evalsEnabled,
      label: 'Test Cases',
      icon: <ENTITY_ICONS.evaluationResults className="size-4" />,
      to: getEvaluationResultsRoute(workspace),
      count: counts.testCases,
    },
    {
      key: 'experiments',
      enabled: experimentEnabled,
      label: 'Experiments',
      icon: <ENTITY_ICONS.experiments className="size-4" />,
      to: getExperimentRoute(workspace),
      count: counts.experiments,
    },
    {
      key: 'custom-models',
      enabled: customizerEnabled,
      label: 'Custom Models',
      icon: <ENTITY_ICONS.customModels className="size-4" />,
      to: getCustomizationJobListRoute(workspace),
      count: counts.customModels,
    },
  ];

  const visibleTiles = tiles.filter((tile) => tile.enabled);
  if (visibleTiles.length === 0) {
    return null;
  }

  return (
    <Stack gap="density-md">
      {visibleTiles.some((tile) => tile.count.isError) && <ServicesDegradedBanner />}
      <Grid colMinWidth={TILE_MIN_WIDTH} gap="density-md">
        {visibleTiles.map((tile) => (
          <StatTile
            key={tile.key}
            variant="actionable"
            label={tile.label}
            value={formatCount(tile.count)}
            icon={tile.icon}
            to={tile.to}
          />
        ))}
      </Grid>
    </Stack>
  );
};
