// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { RouteErrorPanel } from '@nemo/common/src/components/ErrorPanel';
import { ENTITY_ICONS } from '@nemo/common/src/constants/entityIcons';
import { AGENT_OPTIMIZATIONS_ENABLED, MONITOR_ENABLED } from '@studio/constants/environment';
import { ROUTES } from '@studio/constants/routes';
import { AGENT_DETAIL_PAGES } from '@studio/routes/agents/AgentDetailRoute/tabs';
import { LegacyAgentJobRedirect } from '@studio/routes/agents/LegacyAgentJobRedirect';
import { iconColorClass } from '@studio/routes/constants';
import { lazyRoute } from '@studio/routes/lazyRoute';
import { gateIntakeRoutes, getAgentMonitorRoute } from '@studio/routes/utils';
import type { RouteObject } from 'react-router';

const AgentsListRoute = lazyRoute(() =>
  import('@studio/routes/agents/AgentsListRoute').then((m) => ({
    default: m.AgentsListRoute,
  }))
);
const AgentDetailRoute = lazyRoute(() =>
  import('@studio/routes/agents/AgentDetailRoute').then((m) => ({
    default: m.AgentDetailRoute,
  }))
);
const AgentSessionDetailRoute = lazyRoute(() =>
  import('@studio/routes/agents/AgentSessionDetailRoute').then((m) => ({
    default: m.AgentSessionDetailRoute,
  }))
);
const AgentEvaluationNewRoute = lazyRoute(() =>
  import('@studio/routes/agents/AgentEvaluationNewRoute').then((m) => ({
    default: m.AgentEvaluationNewRoute,
  }))
);
const AgentMonitorRoute = lazyRoute(() =>
  import('@studio/routes/agents/AgentMonitorRoute').then((m) => ({
    default: m.AgentMonitorRoute,
  }))
);
const AgentEvaluationDetailRoute = lazyRoute(() =>
  import('@studio/routes/agents/AgentEvaluationsRoute').then((m) => ({
    default: m.AgentEvaluationDetailRoute,
  }))
);
const AgentOptimizationDetailRoute =
  AGENT_OPTIMIZATIONS_ENABLED &&
  lazyRoute(() =>
    import('@studio/routes/agents/AgentOptimizationDetailRoute/index').then((m) => ({
      default: m.AgentOptimizationDetailRoute,
    }))
  );

export const agentRoutes: RouteObject[] = [
  {
    path: ROUTES.workspace.agentsList,
    element: <AgentsListRoute />,
    errorElement: <RouteErrorPanel title="Agents" />,
  },
  {
    path: ROUTES.workspace.agentsNew,
    element: <AgentsListRoute isNew />,
    errorElement: <RouteErrorPanel title="Agents" />,
  },
  ...(MONITOR_ENABLED
    ? [
        {
          path: ROUTES.workspace.agentMonitor,
          element: <AgentMonitorRoute />,
          errorElement: <RouteErrorPanel title="Monitor" />,
        },
      ]
    : []),
  ...AGENT_DETAIL_PAGES.map(({ path, ...page }) => ({
    path,
    element: <AgentDetailRoute {...page} />,
    errorElement: <RouteErrorPanel title="Agent details" />,
  })),
  {
    path: ROUTES.workspace.agentEvaluationDetail,
    element: <AgentEvaluationDetailRoute />,
    errorElement: <RouteErrorPanel title="Agent Evaluation" />,
  },
  {
    path: ROUTES.workspace.agentEvaluationDetailLegacy,
    element: <LegacyAgentJobRedirect to={ROUTES.workspace.agentEvaluationDetail} />,
  },
  ...(AgentOptimizationDetailRoute
    ? [
        {
          path: ROUTES.workspace.agentOptimizationDetail,
          element: <AgentOptimizationDetailRoute />,
          errorElement: <RouteErrorPanel title="Agent Optimization" />,
        },
        {
          path: ROUTES.workspace.agentOptimizationDetailLegacy,
          element: <LegacyAgentJobRedirect to={ROUTES.workspace.agentOptimizationDetail} />,
        },
      ]
    : []),
  {
    path: ROUTES.workspace.agentEvaluationNew,
    element: <AgentEvaluationNewRoute />,
    errorElement: <RouteErrorPanel title="Run Agent Evaluation" />,
  },
  {
    path: ROUTES.workspace.agentDetail,
    element: <AgentDetailRoute />,
    errorElement: <RouteErrorPanel title="Agent details" />,
  },
  ...gateIntakeRoutes({
    path: ROUTES.workspace.agentSession,
    element: <AgentSessionDetailRoute />,
    errorElement: <RouteErrorPanel title="Agent session" />,
  }),
];

/** WorkspaceSideNav builds the Agents row itself, so it takes the page's preload from here. */
export const preloadAgentsListPage = AgentsListRoute.preload;

const NavIcon = ENTITY_ICONS.agentMonitorRuns;

export const getAgentSideNavItems = (workspace: string) =>
  MONITOR_ENABLED
    ? [
        {
          id: 'agent-monitor',
          slotIcon: <NavIcon className={iconColorClass} />,
          slotLabel: 'Monitor',
          href: getAgentMonitorRoute(workspace),
          prefetch: AgentMonitorRoute.preload,
        },
      ]
    : [];
