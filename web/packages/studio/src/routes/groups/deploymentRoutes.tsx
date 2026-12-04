// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { RouteErrorPanel } from '@nemo/common/src/components/ErrorPanel';
import { ENTITY_ICONS } from '@nemo/common/src/constants/entityIcons';
import { ROUTES } from '@studio/constants/routes';
import { iconColorClass } from '@studio/routes/constants';
import { lazyRoute } from '@studio/routes/lazyRoute';
import { getWorkspaceDeploymentsRoute } from '@studio/routes/utils';
import type { RouteObject } from 'react-router';

const DeploymentsListRoute = lazyRoute(() =>
  import('@studio/routes/DeploymentsListRoute').then((module) => ({
    default: module.DeploymentsListRoute,
  }))
);

const NewDeploymentRoute = lazyRoute(() =>
  import('@studio/routes/NewDeploymentRoute').then((module) => ({
    default: module.NewDeploymentRoute,
  }))
);

export const deploymentRoutes: RouteObject[] = [
  {
    element: <DeploymentsListRoute />,
    errorElement: <RouteErrorPanel title="Deployments" />,
    children: [
      { path: ROUTES.workspace.deployments, element: null },
      { path: ROUTES.workspace.deploymentsDeployment, element: null },
    ],
  },
  {
    path: ROUTES.workspace.deploymentsNew,
    element: <NewDeploymentRoute />,
    errorElement: <RouteErrorPanel title="Create Deployment" />,
  },
];

const NavIcon = ENTITY_ICONS.deployments;

export const getDeploymentSideNavItems = (workspace: string) => [
  {
    id: 'deployments',
    slotIcon: <NavIcon className={iconColorClass} />,
    slotLabel: 'Deployments',
    href: getWorkspaceDeploymentsRoute(workspace),
    prefetch: DeploymentsListRoute.preload,
  },
];
