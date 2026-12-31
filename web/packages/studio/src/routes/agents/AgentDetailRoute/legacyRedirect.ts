// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import {
  AGENT_DETAIL_PAGES,
  AGENT_DETAIL_TABS,
  DEFAULT_TAB,
  OptimizationView,
  VIEW_SEARCH_PARAM,
} from '@studio/routes/agents/AgentDetailRoute/tabs';
import {
  getAgentDetailRoute,
  getAgentOptimizationViewRoute,
  getAgentRunEvaluationRoute,
  getAgentTabRoute,
} from '@studio/routes/utils';

const TAB_PARAM = 'tab';
const ACTION_PARAM = 'action';

const TAB_ALIASES: Record<string, string> = { 'chat-playground': 'chat' };

const isOptimizationView = (value: string | null): value is OptimizationView =>
  AGENT_DETAIL_PAGES.some(({ optimizationView }) => optimizationView === value);

export const getLegacyAgentDetailRedirect = (
  workspace: string,
  agentName: string,
  searchParams: URLSearchParams
): string | undefined => {
  const requestedTab = searchParams.get(TAB_PARAM);
  const action = searchParams.get(ACTION_PARAM);
  if (requestedTab === null && action === null) {
    return undefined;
  }
  if (action === 'run-evaluation') {
    return getAgentRunEvaluationRoute(workspace, agentName);
  }

  const tabName = action === 'optimize' ? 'optimizations' : (requestedTab ?? DEFAULT_TAB);
  const tab = AGENT_DETAIL_TABS.find(({ value }) => value === (TAB_ALIASES[tabName] ?? tabName));
  if (!tab || tab.value === DEFAULT_TAB) {
    return getAgentDetailRoute(workspace, agentName);
  }
  if (tab.value === 'optimizations') {
    const view = searchParams.get(VIEW_SEARCH_PARAM);
    const requestedView = isOptimizationView(view) ? view : OptimizationView.Table;
    return getAgentOptimizationViewRoute(
      workspace,
      agentName,
      action === 'optimize' ? OptimizationView.Strategy : requestedView
    );
  }

  const rest = new URLSearchParams(searchParams);
  rest.delete(TAB_PARAM);
  rest.delete(ACTION_PARAM);
  const path = getAgentTabRoute(workspace, agentName, tab.value);
  return rest.size ? `${path}?${rest}` : path;
};
