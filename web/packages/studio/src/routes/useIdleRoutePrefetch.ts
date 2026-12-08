// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { readMode } from '@nemo/runtime-config';
import { type Prefetch, startIdlePrefetch } from '@studio/routes/idlePrefetch';
import { useEffect } from 'react';

// Unit tests render the side nav constantly; importing every page module there only slows them.
const IDLE_PREFETCH_ENABLED = readMode() !== 'test';

/**
 * Once the current page has loaded and the browser is idle, loads the given pages' code in the
 * background. Pass a memoized list: a new list restarts the queue (cheaply, since pages already
 * loaded resolve at once). Stops on unmount.
 */
export const useIdleRoutePrefetch = (
  prefetches: readonly Prefetch[],
  enabled = IDLE_PREFETCH_ENABLED
): void => {
  useEffect(() => (enabled ? startIdlePrefetch(prefetches) : undefined), [prefetches, enabled]);
};
