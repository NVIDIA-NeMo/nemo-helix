// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import type { DetailPageTab } from '@studio/components/Layouts/DetailPageLayout';
import {
  AGENT_OPTIMIZATIONS_ENABLED,
  INTAKE_ENABLED,
  OPTIMIZER_ENABLED,
} from '@studio/constants/environment';

export const TAB_SEARCH_PARAM = 'tab';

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

/**
 * Opens a modal on arrival, for callers elsewhere in Studio that link to an action rather than
 * a tab. One-shot: the route strips it once handled, so reload and Back do not reopen the modal.
 */
export const ACTION_SEARCH_PARAM = 'action';

/**
 * Which view the selected tab is showing, for tabs that have more than one. `tab` already belongs
 * to the outer tabs, so the views get their own parameter. Each tab reads only the values it
 * knows, and absent means its default view.
 */
export const VIEW_SEARCH_PARAM = 'view';

/** Table, then how to set the study up, then — for a guided path — that strategy's form. */
export enum OptimizationView {
  Table = 'table',
  Strategy = 'strategy',
  Form = 'form',
  Routing = 'routing',
}

export const isOptimizationView = (value: string | null): value is OptimizationView =>
  Object.values(OptimizationView).some((view) => view === value);

export enum InsightsView {
  Insights = 'insights',
  Jobs = 'jobs',
}

export const isInsightsView = (value: string | null): value is InsightsView =>
  Object.values(InsightsView).some((view) => view === value);

export const isAgentDetailTab = (value: string | null): value is AgentDetailTab =>
  AGENT_DETAIL_TABS.some((tab) => tab.value === value);
