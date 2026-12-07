// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import type { Agent } from '@nemo/sdk/generated/agents/schema/Agent';
import { Stack } from '@nvidia/foundations-react-core';
import { InsightsTable } from '@studio/components/InsightsTable';
import { AnalysisConfigPanel } from '@studio/routes/agents/AgentDetailRoute/analysis/AnalysisConfigPanel';
import type { FC } from 'react';

interface InsightsTabProps {
  workspace: string;
  agentName?: string;
  agent?: Agent;
}

/** Per-agent insights customization: periodic analysis and the model pair it runs with. */
export const InsightsTab: FC<InsightsTabProps> = ({ workspace, agentName, agent }) => {
  const ws = agent?.workspace ?? workspace;
  const name = agent?.name ?? agentName;
  return (
    <Stack gap="4" className="h-full w-full">
      <AnalysisConfigPanel workspace={ws} agent={name} />
      {name ? (
        // Fills the height left under the panel; the minimum keeps it usable when the panel is tall.
        <div className="flex min-h-[360px] min-w-0 flex-1 flex-col">
          <InsightsTable workspace={ws} agent={name} />
        </div>
      ) : null}
    </Stack>
  );
};
