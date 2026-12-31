// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import type {
  RowClickHandler,
  RowHrefGetter,
} from '@nemo/common/src/components/StudioDataView/hooks/useRowClick';
import { useCallback, useLayoutEffect, useMemo, useRef } from 'react';
import { useNavigate } from 'react-router';

const wantsNewTab = (event: React.MouseEvent): boolean =>
  event.metaKey || event.ctrlKey || event.button === 1;

export function useRowNavigation() {
  const navigate = useNavigate();

  return useCallback(
    (event: React.MouseEvent | undefined, href: string) => {
      if (event && wantsNewTab(event)) {
        window.open(href, '_blank', 'noopener,noreferrer');
        return;
      }
      navigate(href);
    },
    [navigate]
  );
}

/**
 * Makes each row of a `StudioDataView` open the page `getHref` returns. Spread the result onto the
 * data view: clicking a row opens its page (in a new tab with Cmd, Ctrl, or a middle click), and
 * hovering or focusing a row starts loading that page's code. Rows `getHref` maps to `undefined`
 * open nothing.
 */
export function useRowLinks<DataType>(getHref: RowHrefGetter<DataType>): {
  onRowClick: RowClickHandler<DataType>;
  getRowHref: RowHrefGetter<DataType>;
} {
  const openRow = useRowNavigation();
  // Callers pass a new `getHref` each render. Keep the handlers stable anyway: a new handler would
  // rebuild the data view's columns and remount every cell. The getter is stored after commit, so a
  // render React discards, such as a suspended route transition, can't leave its getter behind.
  const getHrefRef = useRef(getHref);
  useLayoutEffect(() => {
    getHrefRef.current = getHref;
  });
  return useMemo(
    () => ({
      onRowClick: (row, _index, event) => {
        const href = getHrefRef.current(row);
        if (href) {
          openRow(event, href);
        }
      },
      getRowHref: (row) => getHrefRef.current(row),
    }),
    [openRow]
  );
}
