// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import type { AgentDetailTab } from '@studio/routes/agents/AgentDetailRoute/tabs';

export const TRACES_ONLY_COPY = {
  emptyStateTitle: "Needs the agent's code or config",
  ctaLabel: 'Upload code or config',
  tabReasons: {
    chat: 'Chat needs a deployed agent, and this one has no code or config to deploy.',
    evaluations:
      'Evaluations run the agent, which needs a runnable config this agent does not have.',
    optimizations: 'Optimizations tune a runnable config, which this agent does not have.',
    deployments: "Deploying needs the agent's code or config, which this agent does not have.",
    logs: 'Logs come from a deployment, and this agent cannot be deployed without its code or config.',
  } satisfies Partial<Record<AgentDetailTab, string>>,
} as const;

export const tracesOnlyReason = (tab: AgentDetailTab): string | undefined => {
  const reasons: Partial<Record<AgentDetailTab, string>> = TRACES_ONLY_COPY.tabReasons;
  return reasons[tab];
};
