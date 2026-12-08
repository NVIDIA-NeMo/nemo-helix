// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { preloadRoute } from '@studio/components/CommandPalette/preloadRoute';
import { useEffect, useRef } from 'react';

// KUI marks the keyboard- or pointer-highlighted row with this attribute and exposes no callback.
const ACTIVE_ITEM_ATTRIBUTE = 'data-active-item';

/**
 * While the palette is open, start loading the page behind whichever row is highlighted, so the
 * route's code is usually in by the time Enter is pressed.
 */
export const usePreloadOnHighlight = (open: boolean, pathsById: ReadonlyMap<string, string>) => {
  const pathsRef = useRef(pathsById);
  pathsRef.current = pathsById;

  useEffect(() => {
    if (!open) {
      return;
    }
    const preloaded = new Set<string>();
    const observer = new MutationObserver((mutations) => {
      for (const mutation of mutations) {
        const target = mutation.target;
        if (!(target instanceof HTMLElement)) {
          continue;
        }
        if (target.getAttribute(ACTIVE_ITEM_ATTRIBUTE) !== 'true') {
          continue;
        }
        const path = pathsRef.current.get(target.dataset.commandId ?? '');
        if (path && !preloaded.has(path)) {
          preloaded.add(path);
          preloadRoute(path);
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
