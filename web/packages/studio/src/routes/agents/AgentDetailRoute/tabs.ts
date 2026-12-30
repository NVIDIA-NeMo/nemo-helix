// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import type { DetailPageTab } from '@studio/components/Layouts/DetailPageLayout';
import {
  AGENT_OPTIMIZATION_FORM_ENABLED,
  AGENT_OPTIMIZATIONS_ENABLED,
  INTAKE_ENABLED,
  OPTIMIZER_ENABLED,
} from '@studio/constants/environment';
import { ROUTES } from '@studio/constants/routes';

const DETAIL_TABS = [
  'overview',
  'chat',
  'traces',
  'evaluations',
  'insights',
  'optimizations',
  'deployments',
  'logs',
] as const;

export type AgentDetailTab = (typeof DETAIL_TABS)[number];

const TAB_LABELS: Record<AgentDetailTab, string> = {
  overview: 'Overview',
  chat: 'Chat',
  traces: 'Traces',
  evaluations: 'Evaluations',
  insights: 'Insights',
  optimizations: 'Optimizations',
  deployments: 'Deployment',
  logs: 'Logs',
};

const TAB_ENABLED: Partial<Record<AgentDetailTab, boolean>> = {
  traces: INTAKE_ENABLED,
  insights: OPTIMIZER_ENABLED,
  optimizations: AGENT_OPTIMIZATIONS_ENABLED,
};

export const AGENT_DETAIL_TABS: DetailPageTab<AgentDetailTab>[] = DETAIL_TABS.filter(
  (tab) => TAB_ENABLED[tab] ?? true
).map((value) => ({ value, label: TAB_LABELS[value] }));

export const EVAL_TABS: ReadonlySet<AgentDetailTab> = new Set([
  'overview',
  'evaluations',
  'optimizations',
]);

export const DEFAULT_TAB: AgentDetailTab = 'overview';

export const VIEW_SEARCH_PARAM = 'view';

/** Table, then how to set the study up, then — for a guided path — that strategy's form. */
export enum OptimizationView {
  Table = 'table',
  Strategy = 'strategy',
  Form = 'form',
  Routing = 'routing',
}

export const OPTIMIZATION_VIEW_PATHS: Record<OptimizationView, string> = {
  [OptimizationView.Table]: 'optimizations',
  [OptimizationView.Strategy]: 'optimizations/new',
  [OptimizationView.Form]: 'optimizations/new/config-tuning',
  [OptimizationView.Routing]: 'optimizations/new/switchyard',
};

export interface AgentDetailPage {
  tab: AgentDetailTab;
  optimizationView?: OptimizationView;
}

const getOptimizationPages = (): OptimizationView[] => {
  if (!AGENT_OPTIMIZATIONS_ENABLED) {
    return [];
  }
  return AGENT_OPTIMIZATION_FORM_ENABLED
    ? [OptimizationView.Strategy, OptimizationView.Form, OptimizationView.Routing]
    : [OptimizationView.Strategy];
};

export const AGENT_DETAIL_PAGES: (AgentDetailPage & { path: string })[] = [
  ...AGENT_DETAIL_TABS.filter(({ value }) => value !== DEFAULT_TAB).map(({ value }) => ({
    path: `${ROUTES.workspace.agentDetail}/${value}`,
    tab: value,
  })),
  ...getOptimizationPages().map((optimizationView) => ({
    path: `${ROUTES.workspace.agentDetail}/${OPTIMIZATION_VIEW_PATHS[optimizationView]}`,
    tab: 'optimizations' as const,
    optimizationView,
  })),
];
