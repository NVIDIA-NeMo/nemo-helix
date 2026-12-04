// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { RouteErrorPanel } from '@nemo/common/src/components/ErrorPanel';
import { Apps } from '@nemo/icons/icons';
import {
  ASSISTANT_STUDIO_ENABLED,
  DASHBOARD_ROUTE_ENABLED,
  DASHBOARD_SANDBOX_ENABLED,
} from '@studio/constants/environment';
import { ROUTES } from '@studio/constants/routes';
import { iconColorClass } from '@studio/routes/constants';
import { lazyRoute } from '@studio/routes/lazyRoute';
import {
  gateAssistantStudioRoutes,
  gateDashboardRoutes,
  getWorkspaceDashboardRoute,
} from '@studio/routes/utils';
import type { RouteObject } from 'react-router';

const DashboardLandingRoute = lazyRoute(() =>
  import('@studio/routes/DashboardLandingRoute').then((module) => ({
    default: module.DashboardLandingRoute,
  }))
);
const WorkspaceDashboardRoute = lazyRoute(() =>
  import('@studio/routes/WorkspaceDashboardRoute').then((module) => ({
    default: module.WorkspaceDashboardRoute,
  }))
);
const WorkspaceDashboardHomeRoute = lazyRoute(() =>
  import('@studio/routes/WorkspaceDashboardHomeRoute').then((module) => ({
    default: module.WorkspaceDashboardHomeRoute,
  }))
);
const AssistantChatRoute = lazyRoute(() =>
  import('@studio/routes/agents/AssistantChatRoute').then((module) => ({
    default: module.AssistantChatRoute,
  }))
);

/**
 * Picks which page renders at `/workspaces/:workspace/dashboard`; DASHBOARD_SANDBOX_ENABLED wins
 * over ASSISTANT_STUDIO_ENABLED since the new dashboard replaces every prior landing. The side-nav
 * row prefetches the same pick, so it never loads a dashboard the route will not render.
 */
const getDashboardPage = () => {
  if (DASHBOARD_SANDBOX_ENABLED) return WorkspaceDashboardHomeRoute;
  if (ASSISTANT_STUDIO_ENABLED) return DashboardLandingRoute;
  return WorkspaceDashboardRoute;
};

const DashboardPage = getDashboardPage();

export const dashboardRoutes: RouteObject[] = gateDashboardRoutes([
  {
    path: ROUTES.workspace.dashboard,
    element: <DashboardPage />,
    errorElement: <RouteErrorPanel title="Workspace" />,
  },
  ...gateAssistantStudioRoutes([
    {
      path: ROUTES.workspace.assistantChat,
      element: <AssistantChatRoute />,
      errorElement: <RouteErrorPanel title="NeMo Assistant" />,
    },
  ]),
]);

export const getDashboardSideNavItems = (workspace: string) =>
  DASHBOARD_ROUTE_ENABLED
    ? [
        {
          id: 'dashboard',
          slotIcon: <Apps className={iconColorClass} />,
          slotLabel: 'Dashboard',
          href: getWorkspaceDashboardRoute(workspace),
          prefetch: DashboardPage.preload,
        },
      ]
    : [];
