// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import type { Agent } from '@nemo/sdk/generated/agents/schema/Agent';
import { Stack } from '@nvidia/foundations-react-core';
import { InsightsTable } from '@studio/components/InsightsTable';
import { AGENT_INSIGHTS_TAB_ENABLED } from '@studio/constants/environment';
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
    <Stack
      gap="4"
      className={`mx-auto w-full pb-6 ${AGENT_INSIGHTS_TAB_ENABLED && name ? 'max-w-6xl' : 'max-w-3xl'}`}
    >
      <div className="w-full max-w-3xl">
        <AnalysisConfigPanel workspace={ws} agent={name} />
      </div>
      {AGENT_INSIGHTS_TAB_ENABLED && name ? <InsightsTable workspace={ws} agent={name} /> : null}
    </Stack>
  );
};
