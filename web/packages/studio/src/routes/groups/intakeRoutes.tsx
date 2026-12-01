// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { RouteErrorPanel } from '@nemo/common/src/components/ErrorPanel';
import { ENTITY_ICONS } from '@nemo/common/src/constants/entityIcons';
import { Stack } from '@nvidia/foundations-react-core';
import { AGENT_TRACES_TAB_ENABLED, INTAKE_ENABLED } from '@studio/constants/environment';
import { ROUTES } from '@studio/constants/routes';
import { iconColorClass } from '@studio/routes/constants';
import { INTAKE_FILTER_ACTION_TARGET_ID } from '@studio/routes/IntakeLayout/const';
import { gateIntakeRoutes, getIntakeTracesRoute } from '@studio/routes/utils';
import { type FC, lazy } from 'react';
import { Navigate, type RouteObject } from 'react-router';

const IntakeLayout = lazy(() =>
  import('@studio/routes/IntakeLayout').then((module) => ({ default: module.IntakeLayout }))
);
const IntakeTracesTableRoute = lazy(() =>
  import('@studio/components/IntakeLists/IntakeTracesTable').then(({ IntakeTracesTable }) => {
    const IntakeTracesTableRouteComponent: FC = () => (
      <Stack className="flex-1 min-h-0">
        <IntakeTracesTable slotEndPortalTargetId={INTAKE_FILTER_ACTION_TARGET_ID} />
      </Stack>
    );

    return { default: IntakeTracesTableRouteComponent };
  })
);
const IntakeSpansTableRoute = lazy(() =>
  import('@studio/components/IntakeLists/IntakeSpansTable').then(({ IntakeSpansTable }) => {
    const IntakeSpansTableRouteComponent: FC = () => (
      <Stack className="flex-1 min-h-0">
        <IntakeSpansTable slotEndPortalTargetId={INTAKE_FILTER_ACTION_TARGET_ID} />
      </Stack>
    );

    return { default: IntakeSpansTableRouteComponent };
  })
);
const IntakeSessionDetailRoute = lazy(() =>
  import('@studio/routes/IntakeSessionDetailRoute').then((module) => ({
    default: module.IntakeSessionDetailRoute,
  }))
);

// Traces are agent-scoped (agent detail tab) when the flag is on: no workspace-wide list routes.
const intakeListRoutes: RouteObject[] = AGENT_TRACES_TAB_ENABLED
  ? []
  : [
      {
        path: ROUTES.workspace.intake,
        element: <IntakeLayout />,
        errorElement: <RouteErrorPanel title="Intake" />,
        children: [
          {
            index: true,
            element: <Navigate to="traces" replace />,
          },
          {
            path: ROUTES.workspace.intakeTraces,
            element: <IntakeTracesTableRoute />,
          },
          {
            path: ROUTES.workspace.intakeSpans,
            element: <IntakeSpansTableRoute />,
          },
        ],
      },
    ];

export const intakeRoutes: RouteObject[] = gateIntakeRoutes([
  ...intakeListRoutes,
  {
    path: ROUTES.workspace.intakeSession,
    element: <IntakeSessionDetailRoute />,
    errorElement: <RouteErrorPanel title="Intake" />,
  },
]);

const NavIcon = ENTITY_ICONS.telemetryTraces;

export const getIntakeSideNavItems = (workspace: string) =>
  INTAKE_ENABLED && !AGENT_TRACES_TAB_ENABLED
    ? [
        {
          id: 'traces',
          slotIcon: <NavIcon className={iconColorClass} />,
          slotLabel: 'Traces',
          href: getIntakeTracesRoute(workspace),
        },
      ]
    : [];
