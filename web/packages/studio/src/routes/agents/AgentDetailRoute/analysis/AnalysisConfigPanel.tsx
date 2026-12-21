// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { KVPair } from '@nemo/common/src/components/KVPair';
import { RelativeTime } from '@nemo/common/src/components/RelativeTime';
import { Badge, Grid, Text } from '@nvidia/foundations-react-core';
import { useLatestAnalysisRun } from '@studio/api/useLatestAnalysisRun';
import { DetailPanel } from '@studio/components/DetailPanel';
import { LatestAnalysisRun } from '@studio/routes/agents/AgentDetailRoute/analysis/LatestAnalysisRun';
import { useAnalysisConfig } from '@studio/routes/agents/AgentDetailRoute/analysis/useAnalysisConfig';
import type { FC } from 'react';

interface AnalysisConfigPanelProps {
  workspace: string;
  agent?: string;
}

/**
 * The stored per-agent insights analysis config: whether the periodic controller runs, and the
 * model pair it uses.
 */
export const AnalysisConfigPanel: FC<AnalysisConfigPanelProps> = ({ workspace, agent }) => {
  const { latestRun, isActive: runActive } = useLatestAnalysisRun(workspace, agent);
  const { config, isLoading, notFound, loadFailed } = useAnalysisConfig(workspace, agent);

  if (!agent) {
    return null;
  }

  return (
    <DetailPanel title="Insights analysis">
      {isLoading ? (
        <Text className="text-secondary" kind="body/regular/sm">
          Loading analysis config...
        </Text>
      ) : loadFailed ? (
        <Text className="text-secondary" kind="body/regular/sm">
          Could not load the analysis config for this agent.
        </Text>
      ) : notFound ? (
        <Text className="text-secondary" kind="body/regular/sm">
          Analysis is not set up for this agent. Choose Get Insights to pick its models and run it
          once, or Insights settings to turn on periodic analysis.
        </Text>
      ) : (
        <Grid cols={{ base: 1, md: 2 }} gap="4">
          {latestRun ? (
            <div className="md:col-span-2">
              <LatestAnalysisRun workspace={workspace} run={latestRun} isActive={runActive} />
            </div>
          ) : null}
          <KVPair
            orientation="vertical"
            label="Periodic analysis"
            value={
              <Badge kind="solid" color={config?.enabled ? 'green' : 'gray'}>
                {config?.enabled ? 'Enabled' : 'Disabled'}
              </Badge>
            }
          />
          <KVPair
            orientation="vertical"
            label="Updated"
            value={config?.updated_at && <RelativeTime datetime={config.updated_at} />}
          />
          <KVPair orientation="vertical" label="Default model" value={config?.default_model} />
          <KVPair orientation="vertical" label="Fast model" value={config?.fast_model} />
        </Grid>
      )}
    </DetailPanel>
  );
};
