// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { RouteErrorPanel } from '@nemo/common/src/components/ErrorPanel';
import { ENTITY_ICONS } from '@nemo/common/src/constants/entityIcons';
import { ROUTES } from '@studio/constants/routes';
import { iconColorClass } from '@studio/routes/constants';
import { lazyRoute } from '@studio/routes/lazyRoute';
import { getDataDesignerRoute } from '@studio/routes/utils';
import { Navigate, type RouteObject } from 'react-router';

const DataDesignerLayout = lazyRoute(() =>
  import('@studio/routes/DataDesignerLayout').then((m) => ({
    default: m.DataDesignerLayout,
  }))
);
const LegacyJobDetailsRedirect = lazyRoute(() =>
  import('@studio/routes/DataDesignerJobDetailsRoute/LegacyJobDetailsRedirect').then((m) => ({
    default: m.LegacyJobDetailsRedirect,
  }))
);
const DataDesignerJobListRoute = lazyRoute(() =>
  import('@studio/routes/DataDesignerJobListRoute').then((m) => ({
    default: m.DataDesignerJobListRoute,
  }))
);
const DataDesignerJobDetailsRoute = lazyRoute(() =>
  import('@studio/routes/DataDesignerJobDetailsRoute').then((m) => ({
    default: m.DataDesignerJobDetailsRoute,
  }))
);
const NewDataDesignerJobRoute = lazyRoute(() =>
  import('@studio/routes/NewDataDesignerJobRoute').then((m) => ({
    default: m.NewDataDesignerJobRoute,
  }))
);
const DataDesignerJobBuildRoute = lazyRoute(() =>
  import('@studio/routes/DataDesignerJobBuildRoute').then((m) => ({
    default: m.DataDesignerJobBuildRoute,
  }))
);
const LegacyNewDataDesignerJobRoute = lazyRoute(() =>
  import('@studio/routes/LegacyNewDataDesignerJobRoute').then((m) => ({
    default: m.LegacyNewDataDesignerJobRoute,
  }))
);

export const dataDesignerRoutes: RouteObject[] = [
  {
    path: ROUTES.workspace.dataDesigner,
    element: <DataDesignerLayout />,
    errorElement: <RouteErrorPanel title="Data Designer" />,
    children: [
      {
        index: true,
        element: <Navigate to="new" replace />,
      },
      {
        path: ROUTES.workspace.dataDesignerJobNew,
        element: <NewDataDesignerJobRoute />,
      },
      {
        path: ROUTES.workspace.dataDesignerJobList,
        element: <DataDesignerJobListRoute />,
      },
    ],
  },
  {
    path: ROUTES.workspace.dataDesignerJobDetails,
    element: <DataDesignerJobDetailsRoute />,
    errorElement: <RouteErrorPanel title="Data Designer" />,
  },
  {
    path: ROUTES.workspace.dataDesignerJobDetailsLegacy,
    element: <LegacyJobDetailsRedirect />,
  },
  {
    path: ROUTES.workspace.dataDesignerJobBuild,
    element: <DataDesignerJobBuildRoute />,
    errorElement: <RouteErrorPanel title="Data Designer" />,
  },
  {
    path: ROUTES.workspace.dataDesignerJobNewLegacy,
    element: <LegacyNewDataDesignerJobRoute />,
    errorElement: <RouteErrorPanel title="Data Designer" />,
  },
];

// Every tab, not just the one the section lands on, so switching tabs never waits on a chunk.
const preloadDataDesignerPage = async () => {
  await Promise.all([
    DataDesignerLayout.preload(),
    NewDataDesignerJobRoute.preload(),
    DataDesignerJobListRoute.preload(),
  ]);
};

const NavIcon = ENTITY_ICONS.dataDesignerJobs;

export const getDataDesignerSideNavItems = (workspace: string) => [
  {
    id: 'data-designer',
    slotIcon: <NavIcon className={iconColorClass} />,
    slotLabel: 'Data Designer',
    href: getDataDesignerRoute(workspace),
    prefetch: preloadDataDesignerPage,
  },
];
