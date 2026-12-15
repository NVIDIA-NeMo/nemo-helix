// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { RouteErrorPanel } from '@nemo/common/src/components/ErrorPanel';
import { ENTITY_ICONS } from '@nemo/common/src/constants/entityIcons';
import { CUSTOMIZER_ENABLED } from '@studio/constants/environment';
import { ROUTES } from '@studio/constants/routes';
import { iconColorClass } from '@studio/routes/constants';
import { lazyRoute } from '@studio/routes/lazyRoute';
import {
  gateCustomizationRoutes,
  gateModelDetailsRoutes,
  getCustomizationRoute,
} from '@studio/routes/utils';
import { Navigate, type RouteObject } from 'react-router';

const CustomizationLayout = lazyRoute(() =>
  import('@studio/routes/CustomizationLayout').then((module) => ({
    default: module.CustomizationLayout,
  }))
);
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
const LegacyJobDetailsRedirect = lazyRoute(() =>
  import('@studio/routes/CustomizationJobDetailsRoute/LegacyJobDetailsRedirect').then((module) => ({
    default: module.LegacyJobDetailsRedirect,
  }))
);
const ModelDetailRoute = lazyRoute(() =>
  import('@studio/routes/ModelDetailRoute').then((module) => ({
    default: module.ModelDetailRoute,
  }))
);

export const customizationRoutes: RouteObject[] = gateCustomizationRoutes([
  {
    path: ROUTES.workspace.customization,
    element: <CustomizationLayout />,
    errorElement: <RouteErrorPanel title="Fine-tuning" />,
    children: [
      {
        index: true,
        element: <Navigate to="new" replace />,
      },
      {
        path: ROUTES.workspace.newCustomizationJob,
        element: <NewCustomizationRoute />,
      },
      {
        path: ROUTES.workspace.customizationJobList,
        element: <CustomizationJobListRoute />,
      },
    ],
  },
  {
    path: ROUTES.workspace.newCustomizationJobScratch,
    element: <NewCustomizationFormRoute />,
    errorElement: <RouteErrorPanel title="Fine-tuning" />,
  },
  {
    path: ROUTES.workspace.customizationJobDetails,
    element: <CustomizationJobDetailsRoute />,
    errorElement: <RouteErrorPanel title="Fine-tuning" />,
  },
  {
    path: ROUTES.workspace.customizationJobDetailsLegacy,
    element: <LegacyJobDetailsRedirect />,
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

const preloadCustomizationPage = async () => {
  await Promise.all([CustomizationLayout.preload(), NewCustomizationRoute.preload()]);
};

const NavIcon = ENTITY_ICONS.customModels;

export const getCustomizationSideNavItems = (workspace: string) =>
  CUSTOMIZER_ENABLED
    ? [
        {
          id: 'custom-models',
          slotIcon: <NavIcon className={iconColorClass} />,
          slotLabel: 'Fine-tuning',
          href: getCustomizationRoute(workspace),
          prefetch: preloadCustomizationPage,
        },
      ]
    : [];
