// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import type { AgentDetailTab } from '@studio/routes/agents/AgentDetailRoute/tabs';

export const TRACES_ONLY_COPY = {
  emptyStateTitle: 'This agent only has traces',
  ctaLabel: 'Upload code or config',
  tabReasons: {
    chat: 'Chat talks to a running deployment. Add the agent’s code or config to deploy your agent.',
    evaluations:
      'Evaluations run the agent against test data. Add the agent’s code or config to begin evaluating.',
    optimizations:
      'Optimizations tune the agent’s config. Add the agent’s code or config to start tuning.',
    deployments: 'Add the agent’s code or config to deploy it from Studio.',
    logs: 'Logs come from a running deployment. Add the agent’s code or config to deploy your agent.',
  } satisfies Partial<Record<AgentDetailTab, string>>,
} as const;

export const tracesOnlyReason = (tab: AgentDetailTab): string | undefined => {
  const reasons: Partial<Record<AgentDetailTab, string>> = TRACES_ONLY_COPY.tabReasons;
  return reasons[tab];
};
