// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { RouteErrorPanel } from '@nemo/common/src/components/ErrorPanel';
import { ENTITY_ICONS } from '@nemo/common/src/constants/entityIcons';
import { GUARDRAILS_ENABLED } from '@studio/constants/environment';
import { ROUTES } from '@studio/constants/routes';
import { iconColorClass } from '@studio/routes/constants';
import { GUARDRAIL_CHECKS_DEFAULT_SUB_TAB } from '@studio/routes/guardrails/GuardrailChecksTab/constants';
import { lazyRoute } from '@studio/routes/lazyRoute';
import { gateGuardrailsRoutes, getGuardrailsRoute } from '@studio/routes/utils';
import { Navigate, type RouteObject } from 'react-router';

const GuardrailsRoute = lazyRoute(() =>
  import('@studio/routes/guardrails/GuardrailsRoute').then((m) => ({
    default: m.GuardrailsRoute,
  }))
);

const GuardrailDetailRoute = lazyRoute(() =>
  import('@studio/routes/guardrails/GuardrailDetailRoute').then((m) => ({
    default: m.GuardrailDetailRoute,
  }))
);

const GuardrailConfigTab = lazyRoute(() =>
  import('@studio/routes/guardrails/GuardrailConfigTab').then((m) => ({
    default: m.GuardrailConfigTab,
  }))
);

const GuardrailChecksTab = lazyRoute(() =>
  import('@studio/routes/guardrails/GuardrailChecksTab').then((m) => ({
    default: m.GuardrailChecksTab,
  }))
);

const GuardrailVirtualModelsTab = lazyRoute(() =>
  import('@studio/routes/guardrails/GuardrailVirtualModelsTab').then((m) => ({
    default: m.GuardrailVirtualModelsTab,
  }))
);

export const guardrailsRoutes: RouteObject[] = gateGuardrailsRoutes([
  {
    path: ROUTES.workspace.guardrails,
    element: <GuardrailsRoute />,
    errorElement: <RouteErrorPanel title="Guardrails" />,
  },
  {
    path: ROUTES.workspace.guardrailDetail,
    element: <GuardrailDetailRoute />,
    errorElement: <RouteErrorPanel title="Guardrails" />,
    children: [
      {
        index: true,
        element: <Navigate to="config" replace />,
      },
      {
        path: ROUTES.workspace.guardrailConfig,
        element: <GuardrailConfigTab />,
      },
      {
        path: ROUTES.workspace.guardrailChecks,
        element: <Navigate to={GUARDRAIL_CHECKS_DEFAULT_SUB_TAB} replace />,
      },
      {
        path: ROUTES.workspace.guardrailChecksSubTab,
        element: <GuardrailChecksTab />,
      },
      {
        path: ROUTES.workspace.guardrailVirtualModels,
        element: <GuardrailVirtualModelsTab />,
      },
    ],
  },
]);

const NavIcon = ENTITY_ICONS.guardrails;

export const getGuardrailsSideNavItems = (workspace: string) =>
  GUARDRAILS_ENABLED
    ? [
        {
          id: 'guardrails',
          slotIcon: <NavIcon className={iconColorClass} />,
          slotLabel: 'Guardrails',
          href: getGuardrailsRoute(workspace),
          prefetch: GuardrailsRoute.preload,
        },
      ]
    : [];
