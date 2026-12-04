// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import {
  canReloadForChunkLoadError,
  isChunkLoadError,
  isChunkReloadInProgress,
  reloadForChunkLoadError,
} from '@nemo/common/src/utils/chunkLoadRecovery';
import { useEffect, useState } from 'react';

/**
 * For a route errorElement. When the route failed because a lazily loaded file no longer exists
 * (Studio was upgraded under this tab), reloads the page and returns true, so the caller renders
 * nothing instead of an error. Also returns true for any error while such a reload is under way.
 * Returns false, leaving the page alone, for other errors or when the loop guard forbids a reload.
 */
export const useReloadOnChunkLoadError = (error: unknown): boolean => {
  const [reloading, setReloading] = useState(
    () => isChunkReloadInProgress() || (isChunkLoadError(error) && canReloadForChunkLoadError())
  );

  useEffect(() => {
    // The reload can still be refused, for example when sessionStorage is full.
    if (reloading && !reloadForChunkLoadError()) {
      setReloading(false);
    }
  }, [reloading]);

  return reloading;
};
