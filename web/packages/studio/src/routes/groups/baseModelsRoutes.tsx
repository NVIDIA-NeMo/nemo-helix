// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { RouteErrorPanel } from '@nemo/common/src/components/ErrorPanel';
import { ENTITY_ICONS } from '@nemo/common/src/constants/entityIcons';
import { MODEL_DETAILS_ENABLED } from '@studio/constants/environment';
import { ROUTES } from '@studio/constants/routes';
import { iconColorClass } from '@studio/routes/constants';
import { lazyRoute } from '@studio/routes/lazyRoute';
import { gateModelDetailsRoutes, getWorkspaceBaseModelsRoute } from '@studio/routes/utils';
import type { RouteObject } from 'react-router';

const BaseModelsIcon = ENTITY_ICONS.baseModels;

const WorkspaceBaseModelsRoute = lazyRoute(() =>
  import('@studio/routes/WorkspaceBaseModelsRoute').then((module) => ({
    default: module.WorkspaceBaseModelsRoute,
  }))
);
const ModelDetailRoute = lazyRoute(() =>
  import('@studio/routes/ModelDetailRoute').then((module) => ({
    default: module.ModelDetailRoute,
  }))
);
const NewModelRoute = lazyRoute(() =>
  import('@studio/routes/NewModelRoute').then((module) => ({
    default: module.NewModelRoute,
  }))
);

export const baseModelsRoutes: RouteObject[] = [
  {
    element: <WorkspaceBaseModelsRoute />,
    children: [
      { path: ROUTES.workspace.baseModels, element: null },
      ...(MODEL_DETAILS_ENABLED ? [] : [{ path: ROUTES.workspace.baseModelsModel, element: null }]),
    ],
  },
  {
    path: ROUTES.workspace.baseModelsNew,
    element: <NewModelRoute />,
    errorElement: <RouteErrorPanel title="Create Model" />,
  },
  ...gateModelDetailsRoutes({
    path: ROUTES.workspace.baseModelsModel,
    element: <ModelDetailRoute parent="catalog" />,
    errorElement: <RouteErrorPanel title="Model" />,
  }),
];

export const getBaseModelsSideNavItems = (workspace: string) => [
  {
    id: 'base-models',
    slotIcon: <BaseModelsIcon className={iconColorClass} />,
    slotLabel: 'Model Catalog',
    href: getWorkspaceBaseModelsRoute(workspace),
    prefetch: WorkspaceBaseModelsRoute.preload,
  },
];
