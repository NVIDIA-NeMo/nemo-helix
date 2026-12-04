// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { RouteErrorPanel } from '@nemo/common/src/components/ErrorPanel';
import { ENTITY_ICONS } from '@nemo/common/src/constants/entityIcons';
import { ROUTES } from '@studio/constants/routes';
import { iconColorClass } from '@studio/routes/constants';
import { lazyRoute } from '@studio/routes/lazyRoute';
import { getWorkspaceFilesetsRoute } from '@studio/routes/utils';
import type { RouteObject } from 'react-router';

const FilesetNewRoute = lazyRoute(() =>
  import('@studio/routes/FilesetNewRoute').then((module) => ({ default: module.FilesetNewRoute }))
);
const FilesetListRoute = lazyRoute(() =>
  import('@studio/routes/FilesetListRoute').then((module) => ({ default: module.FilesetListRoute }))
);
const DatasetListRoute = lazyRoute(() =>
  import('@studio/routes/DatasetListRoute').then((module) => ({ default: module.DatasetListRoute }))
);
const DatasetDetailRoute = lazyRoute(() =>
  import('@studio/routes/DatasetDetailRoute').then((module) => ({
    default: module.DatasetDetailRoute,
  }))
);
const FilesetDetailRoute = lazyRoute(() =>
  import('@studio/routes/FilesetDetailRoute').then((module) => ({
    default: module.FilesetDetailRoute,
  }))
);
const FilesetDetailTabContent = lazyRoute(() =>
  import('@studio/routes/FilesetDetailRoute/FilesetDetailTabContent').then((module) => ({
    default: module.FilesetDetailTabContent,
  }))
);

export const filesetRoutes: RouteObject[] = [
  {
    path: ROUTES.workspace.datasets,
    element: <DatasetListRoute />,
    errorElement: <RouteErrorPanel title="Datasets" />,
  },
  {
    path: ROUTES.workspace.datasetDetail,
    element: <DatasetDetailRoute />,
    errorElement: <RouteErrorPanel title="Dataset" />,
    children: [
      {
        path: ROUTES.workspace.datasetDetailTab,
        element: <FilesetDetailTabContent />,
      },
    ],
  },
  {
    path: ROUTES.workspace.filesets,
    element: <FilesetListRoute />,
    errorElement: <RouteErrorPanel title="Filesets" />,
    children: [
      {
        path: ROUTES.workspace.filesetNew,
        element: <FilesetNewRoute />,
      },
    ],
  },
  {
    path: ROUTES.workspace.filesetDetail,
    element: <FilesetDetailRoute />,
    errorElement: <RouteErrorPanel title="Fileset" />,
    children: [
      {
        path: ROUTES.workspace.filesetDetailTab,
        element: <FilesetDetailTabContent />,
      },
    ],
  },
];

/** WorkspaceSideNav builds the Datasets row itself, so it takes the page's preload from here. */
export const preloadDatasetListPage = DatasetListRoute.preload;

const NavIcon = ENTITY_ICONS.filesets;

export const getFilesetSideNavItems = (workspace: string) => [
  {
    id: 'datasets',
    slotIcon: <NavIcon className={iconColorClass} />,
    slotLabel: 'Filesets',
    href: getWorkspaceFilesetsRoute(workspace),
    prefetch: FilesetListRoute.preload,
  },
];
