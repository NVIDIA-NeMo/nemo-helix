// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { RouteErrorPanel } from '@nemo/common/src/components/ErrorPanel';
import { ENTITY_ICONS } from '@nemo/common/src/constants/entityIcons';
import { ROUTES } from '@studio/constants/routes';
import { iconColorClass } from '@studio/routes/constants';
import { lazyRoute } from '@studio/routes/lazyRoute';
import { getWorkspaceInferenceProvidersRoute } from '@studio/routes/utils';
import type { RouteObject } from 'react-router';

const InferenceProvidersListRoute = lazyRoute(() =>
  import('@studio/routes/InferenceProvidersListRoute').then((module) => ({
    default: module.InferenceProvidersListRoute,
  }))
);

export const inferenceProviderRoutes: RouteObject[] = [
  {
    path: ROUTES.workspace.inferenceProviders,
    element: <InferenceProvidersListRoute />,
    errorElement: <RouteErrorPanel title="Inference Providers" />,
  },
  {
    path: ROUTES.workspace.inferenceProvidersNew,
    element: <InferenceProvidersListRoute isNew />,
    errorElement: <RouteErrorPanel title="Inference Providers" />,
  },
];

const InferenceProvidersIcon = ENTITY_ICONS.inferenceProviders;

export const getInferenceProviderSideNavItems = (workspace: string) => [
  {
    id: 'inference-providers',
    slotIcon: <InferenceProvidersIcon className={iconColorClass} />,
    slotLabel: 'Inference Providers',
    href: getWorkspaceInferenceProvidersRoute(workspace),
    prefetch: InferenceProvidersListRoute.preload,
  },
];
