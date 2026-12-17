// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { prefetchRoute } from '@nemo/common/src/utils/prefetchRoute';
import { useEffect, useRef } from 'react';

// KUI marks the keyboard- or pointer-highlighted row with this attribute and exposes no callback.
const ACTIVE_ITEM_ATTRIBUTE = 'data-active-item';
const HIGHLIGHTED_ROW = `[${ACTIVE_ITEM_ATTRIBUTE}="true"]`;

/**
 * While the palette is open, prefetch the page behind whichever row is highlighted, including the row
 * highlighted when it opens, so its code is usually in by the time Enter is pressed. Rows find their path through `data-command-id`.
 */
export const usePrefetchOnHighlight = (open: boolean, pathsById: ReadonlyMap<string, string>) => {
  const pathsRef = useRef(pathsById);
  pathsRef.current = pathsById;

  useEffect(() => {
    if (!open) {
      return;
    }
    const prefetchIfHighlighted = (element: Element) => {
      if (!(element instanceof HTMLElement)) {
        return;
      }
      if (element.getAttribute(ACTIVE_ITEM_ATTRIBUTE) !== 'true') {
        return;
      }
      const path = pathsRef.current.get(element.dataset.commandId ?? '');
      if (path) {
        // A command's path can carry a query or hash; the router matches the pathname alone.
        prefetchRoute(path.split(/[?#]/)[0]);
      }
    };
    const highlightedWithin = (root: Element) => [root, ...root.querySelectorAll(HIGHLIGHTED_ROW)];

    const observer = new MutationObserver((mutations) => {
      // One batch can report a row twice, such as a row added and then highlighted.
      const rows = new Set<Element>();
      for (const mutation of mutations) {
        if (mutation.type === 'attributes') {
          rows.add(mutation.target as Element);
          continue;
        }
        // Rows can be drawn already highlighted, such as the first row after typing.
        for (const node of mutation.addedNodes) {
          if (node instanceof Element) {
            highlightedWithin(node).forEach((row) => rows.add(row));
          }
        }
      }
      rows.forEach(prefetchIfHighlighted);
    });
    observer.observe(document.body, {
      subtree: true,
      childList: true,
      attributes: true,
      attributeFilter: [ACTIVE_ITEM_ATTRIBUTE],
    });
    // The palette usually opens with a row already highlighted, which no mutation reports.
    document.body.querySelectorAll(HIGHLIGHTED_ROW).forEach(prefetchIfHighlighted);
    return () => observer.disconnect();
  }, [open]);
};
