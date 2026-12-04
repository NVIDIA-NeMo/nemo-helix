// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { RouteErrorPanel } from '@nemo/common/src/components/ErrorPanel';
import { OPTIMIZER_ENABLED } from '@studio/constants/environment';
import { ROUTES } from '@studio/constants/routes';
import { lazyRoute } from '@studio/routes/lazyRoute';
import { gateOptimizerRoutes } from '@studio/routes/utils';
import type { RouteObject } from 'react-router';

const OptimizerInsightRoute =
  OPTIMIZER_ENABLED &&
  lazyRoute(() =>
    import('@studio/routes/optimizer/OptimizerInsightRoute').then((m) => ({
      default: m.OptimizerInsightRoute,
    }))
  );

export const optimizerRoutes: RouteObject[] = gateOptimizerRoutes(
  OptimizerInsightRoute
    ? [
        {
          path: ROUTES.workspace.optimizerInsight,
          element: <OptimizerInsightRoute />,
          errorElement: <RouteErrorPanel title="Insight" />,
        },
      ]
    : []
);
