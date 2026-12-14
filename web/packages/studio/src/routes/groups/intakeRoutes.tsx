// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { RouteErrorPanel } from '@nemo/common/src/components/ErrorPanel';
import { ROUTES } from '@studio/constants/routes';
import { lazyRoute } from '@studio/routes/lazyRoute';
import { gateIntakeRoutes } from '@studio/routes/utils';
import type { RouteObject } from 'react-router';

const IntakeSessionDetailRoute = lazyRoute(() =>
  import('@studio/routes/IntakeSessionDetailRoute').then((module) => ({
    default: module.IntakeSessionDetailRoute,
  }))
);

export const intakeRoutes: RouteObject[] = gateIntakeRoutes([
  {
    path: ROUTES.workspace.intakeSession,
    element: <IntakeSessionDetailRoute />,
    errorElement: <RouteErrorPanel title="Intake" />,
  },
]);
