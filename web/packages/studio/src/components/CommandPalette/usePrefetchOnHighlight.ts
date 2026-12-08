// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { prefetchRoute } from '@nemo/common/src/utils/prefetchRoute';
import { useEffect, useRef } from 'react';

// KUI marks the keyboard- or pointer-highlighted row with this attribute and exposes no callback.
const ACTIVE_ITEM_ATTRIBUTE = 'data-active-item';

/**
 * While the palette is open, prefetch the page behind whichever row is highlighted, so its code is
 * usually in by the time Enter is pressed. Rows find their path through `data-command-id`.
 */
export const usePrefetchOnHighlight = (open: boolean, pathsById: ReadonlyMap<string, string>) => {
  const pathsRef = useRef(pathsById);
  pathsRef.current = pathsById;

  useEffect(() => {
    if (!open) {
      return;
    }
    const observer = new MutationObserver((mutations) => {
      for (const { target } of mutations) {
        if (!(target instanceof HTMLElement)) {
          continue;
        }
        if (target.getAttribute(ACTIVE_ITEM_ATTRIBUTE) !== 'true') {
          continue;
        }
        const path = pathsRef.current.get(target.dataset.commandId ?? '');
        if (path) {
          // A command's path can carry a query or hash; the router matches the pathname alone.
          prefetchRoute(path.split(/[?#]/)[0]);
        }
      }
    });
    observer.observe(document.body, {
      subtree: true,
      attributes: true,
      attributeFilter: [ACTIVE_ITEM_ATTRIBUTE],
    });
    return () => observer.disconnect();
  }, [open]);
};
