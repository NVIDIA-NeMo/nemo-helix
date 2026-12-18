// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { RouteErrorPanel } from '@nemo/common/src/components/ErrorPanel';
import { ENTITY_ICONS } from '@nemo/common/src/constants/entityIcons';
import { ANONYMIZER_ENABLED } from '@studio/constants/environment';
import { ROUTES } from '@studio/constants/routes';
import { iconColorClass } from '@studio/routes/constants';
import { lazyRoute } from '@studio/routes/lazyRoute';
import { gateAnonymizerRoutes, getWorkspaceAnonymizerRoute } from '@studio/routes/utils';
import type { FC } from 'react';
import type { RouteObject } from 'react-router';

const AnonymizerListRoute =
  ANONYMIZER_ENABLED &&
  lazyRoute(() =>
    import('@studio/routes/AnonymizerListRoute').then((m) => ({
      default: m.AnonymizerListRoute as FC,
    }))
  );
const AnonymizerBuilderRoute =
  ANONYMIZER_ENABLED &&
  lazyRoute(() =>
    import('@studio/routes/AnonymizerBuilderRoute').then((m) => ({
      default: m.AnonymizerBuilderRoute as FC,
    }))
  );
const AnonymizerJobDetailRoute =
  ANONYMIZER_ENABLED &&
  lazyRoute(() =>
    import('@studio/routes/AnonymizerJobDetailRoute').then((m) => ({
      default: m.AnonymizerJobDetailRoute as FC,
    }))
  );
const AnonymizerEvaluateJobDetailRoute =
  ANONYMIZER_ENABLED &&
  lazyRoute(() =>
    import('@studio/routes/AnonymizerEvaluateJobDetailRoute').then((m) => ({
      default: m.AnonymizerEvaluateJobDetailRoute as FC,
    }))
  );

export const anonymizerRoutes: RouteObject[] = gateAnonymizerRoutes([
  {
    path: ROUTES.workspace.anonymizer,
    element: AnonymizerListRoute ? <AnonymizerListRoute /> : null,
    errorElement: <RouteErrorPanel title="Anonymizer" />,
  },
  {
    path: ROUTES.workspace.anonymizerNew,
    element: AnonymizerBuilderRoute ? <AnonymizerBuilderRoute /> : null,
    errorElement: <RouteErrorPanel title="Anonymizer" />,
  },
  {
    path: ROUTES.workspace.anonymizerJob,
    element: AnonymizerJobDetailRoute ? <AnonymizerJobDetailRoute /> : null,
    errorElement: <RouteErrorPanel title="Anonymizer" />,
  },
  {
    path: ROUTES.workspace.anonymizerEvaluateJob,
    element: AnonymizerEvaluateJobDetailRoute ? <AnonymizerEvaluateJobDetailRoute /> : null,
    errorElement: <RouteErrorPanel title="Anonymizer" />,
  },
]);

const NavIcon = ENTITY_ICONS.anonymizerJobs;

// AnonymizerListRoute exists exactly when ANONYMIZER_ENABLED is on.
export const getAnonymizerSideNavItems = (workspace: string) =>
  AnonymizerListRoute
    ? [
        {
          id: 'anonymizer',
          slotIcon: <NavIcon className={iconColorClass} />,
          slotLabel: 'Anonymizer',
          href: getWorkspaceAnonymizerRoute(workspace),
          prefetch: AnonymizerListRoute.preload,
        },
      ]
    : [];
