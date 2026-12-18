// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { RouteErrorPanel } from '@nemo/common/src/components/ErrorPanel';
import { Apps } from '@nemo/icons/icons';
import { DASHBOARD_ROUTE_ENABLED } from '@studio/constants/environment';
import { ROUTES } from '@studio/constants/routes';
import { iconColorClass } from '@studio/routes/constants';
import { lazyRoute } from '@studio/routes/lazyRoute';
import { gateDashboardRoutes, getWorkspaceDashboardRoute } from '@studio/routes/utils';
import type { RouteObject } from 'react-router';

const WorkspaceDashboardHomeRoute = lazyRoute(() =>
  import('@studio/routes/WorkspaceDashboardHomeRoute').then((module) => ({
    default: module.WorkspaceDashboardHomeRoute,
  }))
);

const DashboardPage = WorkspaceDashboardHomeRoute;

export const dashboardRoutes: RouteObject[] = gateDashboardRoutes([
  {
    path: ROUTES.workspace.dashboard,
    element: <DashboardPage />,
    errorElement: <RouteErrorPanel title="Workspace" />,
  },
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
