// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { logger } from '@nemo/common/src/utils/logger';
import { lazy, Suspense, type ComponentProps, type FC } from 'react';

const NoPluginNavIcon = () => null;

// Without the catch, a failed chunk (e.g. after a redeploy) reaches the root errorElement.
const PluginNavIcon = lazy(() =>
  import('@studio/plugins/PluginNavIcon')
    .then((m) => ({ default: m.PluginNavIcon }))
    .catch((err: unknown) => {
      logger.warn('[plugins] Failed to load plugin nav icons:', err);
      return { default: NoPluginNavIcon };
    })
);

/** A plugin's nav icon, loaded on demand so the icon map stays out of the main bundle. */
export const LazyPluginNavIcon: FC<ComponentProps<typeof PluginNavIcon>> = (props) => (
  <Suspense>
    <PluginNavIcon {...props} />
  </Suspense>
);
