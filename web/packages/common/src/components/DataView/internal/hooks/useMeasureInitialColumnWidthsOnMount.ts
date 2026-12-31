// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import React from 'react';

import { useIsomorphicLayoutEffect } from './useIsomorphicLayoutEffect';
import { useInnerDataViewContext } from '../state/context';
import { getHeaderId } from '../utils/header-utils';

/**
 * Reads the rendered width of every header cell in the hidden measurement table.
 *
 * Returns `undefined` when the table cannot be measured yet — either because it has no
 * header cells, or because every column reports a width of `0`. Zero widths happen when
 * the table is laid out inside a `display: none` container (e.g. an inactive tab panel),
 * where `getBoundingClientRect()` cannot produce real measurements. Returning `undefined`
 * lets callers keep the measurement table mounted and retry once it becomes visible,
 * instead of persisting bogus zero-width columns that can never recover.
 *
 * @param table - The hidden measurement `<table>` element to read header widths from.
 * @returns A map of column id to measured width, or `undefined` if not yet measurable.
 */
export function measureTableColumnWidths(
  table: HTMLTableElement
): Record<string, number> | undefined {
  const headerCells = table.tHead?.rows[0]?.cells;
  if (!headerCells || headerCells.length === 0) {
    return undefined;
  }

  const widths: Record<string, number> = {};
  let hasNonZeroWidth = false;
  for (const cell of Array.from(headerCells)) {
    const { width } = cell.getBoundingClientRect();
    if (width > 0) {
      hasNonZeroWidth = true;
    }
    widths[getHeaderId(cell.id, true)] = width;
  }

  return hasNonZeroWidth ? widths : undefined;
}

/**
 * Returns the layout width reserved for the vertical scrollbar on `scrollElement`.
 *
 * The virtualized table sets `scrollbar-gutter: stable`, so this gutter is always reserved — even
 * before the content overflows — which makes `offsetWidth - clientWidth` a reliable, stable read of
 * the platform scrollbar width. Returns `0` when no gutter is reserved (e.g. overlay scrollbars on
 * browsers without `scrollbar-gutter` support), where the scrollbar consumes no layout width.
 */
export function getReservedScrollbarWidth(scrollElement: HTMLElement | null | undefined): number {
  if (!scrollElement) {
    return 0;
  }
  const scrollbarWidth = scrollElement.offsetWidth - scrollElement.clientWidth;
  return scrollbarWidth > 0 ? scrollbarWidth : 0;
}

/**
 * One pixel of slack subtracted from the target width when accounting for the scrollbar.
 *
 * `offsetWidth`/`clientWidth` are rounded to whole pixels, so the reserved scrollbar width can be
 * under-measured by almost a pixel. Without this slack the floored column sum can end up fractionally
 * wider than the real content box and reintroduce a hairline horizontal scrollbar.
 */
const SCROLLBAR_SAFETY_PX = 1;

/**
 * Scales column widths down proportionally so their sum fits the scrollport once the reserved
 * scrollbar width is removed.
 *
 * Every column except the last is floored to a whole pixel, and the last column absorbs the leftover
 * remainder so the columns sum to exactly the target width. The target subtracts a one-pixel safety
 * margin (see {@link SCROLLBAR_SAFETY_PX}) so integer-rounded layout reads can never leave the row
 * fractionally wider than the scrollport — guaranteeing no horizontal overflow — while still avoiding
 * the visible right-edge gap that naive per-column flooring would produce.
 */
export function adjustColumnWidthsForScrollbar(
  widths: Record<string, number>,
  scrollbarWidth: number
): Record<string, number> {
  const entries = Object.entries(widths);
  const totalWidth = entries.reduce((sum, [, width]) => sum + width, 0);
  const hasScrollbar = scrollbarWidth > 0 && totalWidth > scrollbarWidth;
  const scale = hasScrollbar ? (totalWidth - scrollbarWidth) / totalWidth : 1;

  const safetyMargin = hasScrollbar ? SCROLLBAR_SAFETY_PX : 0;
  const targetTotal = Math.max(0, Math.floor(totalWidth * scale) - safetyMargin);
  const adjusted: Record<string, number> = {};
  let allocated = 0;
  entries.forEach(([columnId, width], index) => {
    const isLastColumn = index === entries.length - 1;
    const columnWidth = isLastColumn
      ? Math.max(0, targetTotal - allocated)
      : Math.floor(width * scale);
    adjusted[columnId] = columnWidth;
    allocated += columnWidth;
  });
  return adjusted;
}

/**
 * When rendering a virtualized table we lose the ability to use "auto" column sizing because columns
 * are rendered via `flex`. To get around this we render a hidden table to measure the column widths
 * and then use that to set the initial column widths of the virtualized table.
 *
 * The real virtualized table reserves scrollbar space with `scrollbar-gutter: stable`, so it always
 * has a vertical scrollbar gutter. The hidden measurement table measures the full container width,
 * so we subtract the reserved scrollbar width from the measured columns to keep their sum within the
 * scrollport and avoid a horizontal overflow.
 *
 * The measurement only succeeds when the hidden table has a real layout. If the table mounts inside
 * a `display: none` container (e.g. an inactive tab panel) every column measures `0`, so we keep the
 * measurement table mounted and observe it, re-measuring once it becomes visible.
 *
 * To use, pass the `setMeasurementRef` to the hidden `Table` component.
 */
export function useMeasureInitialColumnWidthsOnMount({
  measurementModeRows,
  scrollElementRef,
}: {
  measurementModeRows?: number;
  /** Scroll container for the virtualized table; used to subtract its reserved scrollbar width. */
  scrollElementRef?: React.RefObject<HTMLElement | null>;
}) {
  const { table } = useInnerDataViewContext();
  const [hiddenTable, setHiddenTable] = React.useState<HTMLTableElement | null>(null);
  const [initialWidths, setInitialWidths] = React.useState<Record<string, number>>();

  useIsomorphicLayoutEffect(() => {
    if (!(hiddenTable && measurementModeRows)) {
      return;
    }
    if (initialWidths) {
      return;
    }

    const measure = () => {
      const widths = measureTableColumnWidths(hiddenTable);
      if (widths) {
        const scrollbarWidth = getReservedScrollbarWidth(scrollElementRef?.current);
        const adjusted = adjustColumnWidthsForScrollbar(widths, scrollbarWidth);
        setInitialWidths(adjusted);
        table.setColumnSizing(adjusted);
      }
    };

    // Measure synchronously so columns are correct on the first paint when the table is
    // already visible at mount.
    measure();

    // When the table mounts inside a hidden container the synchronous measurement reports
    // zero widths. Observe size changes so we re-measure once the container becomes visible
    // and the table gains a real layout.
    if (typeof ResizeObserver === 'undefined') {
      return;
    }
    const observer = new ResizeObserver(measure);
    observer.observe(hiddenTable);
    return () => observer.disconnect();
  }, [hiddenTable, measurementModeRows, initialWidths, table]);

  return {
    measured: !!initialWidths,
    setMeasurementRef: setHiddenTable,
  };
}
