// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { RouteErrorPanel } from '@nemo/common/src/components/ErrorPanel';
import { ENTITY_ICONS } from '@nemo/common/src/constants/entityIcons';
import { CUSTOMIZER_ENABLED, MODEL_DETAILS_ENABLED } from '@studio/constants/environment';
import { ROUTES } from '@studio/constants/routes';
import { iconColorClass } from '@studio/routes/constants';
import { lazyRoute } from '@studio/routes/lazyRoute';
import {
  gateCustomizationRoutes,
  gateModelDetailsRoutes,
  getWorkspaceCustomizationJobListRoute,
} from '@studio/routes/utils';
import type { RouteObject } from 'react-router';

const NewCustomizationRoute = lazyRoute(() =>
  import('@studio/routes/NewCustomizationRoute/index').then((module) => ({
    default: module.NewCustomizationRoute,
  }))
);
const NewCustomizationFormRoute = lazyRoute(() =>
  import('@studio/routes/NewCustomizationFormRoute/index').then((module) => ({
    default: module.NewCustomizationFormRoute,
  }))
);
const CustomizationJobListRoute = lazyRoute(() =>
  import('@studio/routes/CustomizationJobListRoute').then((module) => ({
    default: module.CustomizationJobListRoute,
  }))
);
const CustomizationJobDetailsRoute = lazyRoute(() =>
  import('@studio/routes/CustomizationJobDetailsRoute').then((module) => ({
    default: module.CustomizationJobDetailsRoute,
  }))
);
const ModelDetailRoute = lazyRoute(() =>
  import('@studio/routes/ModelDetailRoute').then((module) => ({
    default: module.ModelDetailRoute,
  }))
);

export const customizationRoutes: RouteObject[] = gateCustomizationRoutes([
  {
    path: ROUTES.workspace.newCustomizationJob,
    element: <NewCustomizationRoute />,
    errorElement: <RouteErrorPanel title="Fine-tuning" />,
  },
  {
    path: ROUTES.workspace.newCustomizationJobScratch,
    element: <NewCustomizationFormRoute />,
    errorElement: <RouteErrorPanel title="Fine-tuning" />,
  },
  {
    element: <CustomizationJobListRoute />,
    errorElement: <RouteErrorPanel title="Fine-tuning" />,
    children: [
      { path: ROUTES.workspace.customizationJobList, element: null },
      ...(MODEL_DETAILS_ENABLED
        ? []
        : [
            { path: ROUTES.workspace.modelDetail, element: null },
            { path: ROUTES.workspace.modelAdapterDetail, element: null },
          ]),
    ],
  },
  {
    path: ROUTES.workspace.customizationJobDetails,
    element: <CustomizationJobDetailsRoute />,
    errorElement: <RouteErrorPanel title="Fine-tuning" />,
  },
  ...gateModelDetailsRoutes([
    {
      path: ROUTES.workspace.modelDetail,
      element: <ModelDetailRoute />,
      errorElement: <RouteErrorPanel title="Model" />,
    },
    {
      path: ROUTES.workspace.modelAdapterDetail,
      element: <ModelDetailRoute />,
      errorElement: <RouteErrorPanel title="Model" />,
    },
  ]),
]);

const NavIcon = ENTITY_ICONS.customModels;

export const getCustomizationSideNavItems = (workspace: string) =>
  CUSTOMIZER_ENABLED
    ? [
        {
          id: 'custom-models',
          slotIcon: <NavIcon className={iconColorClass} />,
          slotLabel: 'Fine-tuning',
          href: getWorkspaceCustomizationJobListRoute(workspace),
          prefetch: CustomizationJobListRoute.preload,
        },
      ]
    : [];
