// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { RouteErrorPanel } from '@nemo/common/src/components/ErrorPanel';
import { ROUTES } from '@studio/constants/routes';
import { lazyRoute } from '@studio/routes/lazyRoute';
import { gateMembersRoutes } from '@studio/routes/utils';
import type { RouteObject } from 'react-router';

const WorkspaceMembersRoute = lazyRoute(() =>
  import('@studio/routes/WorkspaceMembersRoute').then((module) => ({
    default: module.WorkspaceMembersRoute,
  }))
);

export const memberRoutes: RouteObject[] = gateMembersRoutes([
  {
    path: ROUTES.workspace.members,
    element: <WorkspaceMembersRoute />,
    errorElement: <RouteErrorPanel title="Members" />,
  },
]);
