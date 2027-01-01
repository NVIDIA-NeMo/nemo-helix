// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import React from 'react';

import type { VirtualizerOptions } from '@tanstack/react-virtual';
import clsx from 'clsx';

import {
  TableContent as CoreTable,
  type TableContentProps,
  type TableVirtualizerConfig,
} from './TableContent';
import { useMeasureInitialColumnWidthsOnMount } from '../hooks/useMeasureInitialColumnWidthsOnMount';
import { useInnerDataViewContext } from '../state/context';

const DEFAULT_ROW_HEIGHT = 56;

const FLEX_HEADER_HEIGHT_AS_MINIMUM =
  '[&_thead_tr]:!h-auto [&_th]:!h-auto [&_th]:min-h-[calc(var(--table-cell-content-height)+var(--table-cell-block-padding)*2)]';

//measure dynamic row height, except in firefox because it measures table border height incorrectly
const getMeasureElement = () =>
  typeof window !== 'undefined' && navigator.userAgent.indexOf('Firefox') === -1
    ? (element: Element) => element?.getBoundingClientRect().height
    : undefined;

export type VirtualizedTableContentProps = Omit<TableContentProps, 'width' | 'virtualizerConfig'> &
  (
    | {
        /**
         * @deprecated Replace with `maxHeight`
         */
        height: React.CSSProperties['height'];
        maxHeight?: never;
      }
    | {
        height?: never;
        /**
         * @remarks
         * Virtualized content requires a height to limit it otherwise it will render at full height
         * and not virtualize its content.
         *
         * If your DataView is contained in a fixed container, you can set `maxHeight` to `100%` to have it
         * fill the container. Just make sure the DataView is forced to overflow to trigger virtualization.
         *
         * @example
         * ```tsx
         * // Render a table with a fixed height of 800px
         * <DataView.Root>
         *   <DataView.VirtualizedTableContent maxHeight={800} />
         * </DataView.Root>
         * ```
         *
         * @example
         * ```tsx
         * // Render a table that fills the container
         * <DataView.Root>
         *   <Card style={{ height: 800 }}>
         *     <DataView.VirtualizedTableContent maxHeight="100%" />
         *   </Card>
         * </DataView.Root>
         * ```
         */
        maxHeight: React.CSSProperties['maxHeight'];
      }
  ) & {
    /**
     * @remarks
     * Number of additional hidden rows to add to the virtualized list.
     *
     * The current virtualizer implementation does not account for subrows. If you are using subrows,
     * you should set this to the number of subrows you expect to render at most(going over is okay,
     * it will just render empty invisible rows) to ensure that the virtualizer will not cut off
     * subrows.
     *
     * @defaultValue 0
     */
    countOffset?: number;

    /**
     * @remarks
     * Max number of rows to render to measure approximate column widths.
     *
     * Virtualized content will render columns at a fixed 150px width by default, which can result
     * in your table not taking the full width of the container. To get a more accurate width that
     * takes up the full width we render a hidden non-virtualized table to measure the column widths.
     * This prop controls the number of rows to render to get a more accurate width.
     *
     * @defaultValue 5
     */
    measurementModeRows?: number;

    /**
     * @remarks
     * The number of items to render outside of the visible window. This helps prevent gaps in the
     * UI when scrolling quickly.
     *
     * @defaultValue 5
     */
    overscan?: number;

    /**
     * @remarks
     * The height of each row in pixels. This is used so the virtualizer can accurately render
     * the correct sized scrollbar.
     *
     * @defaultValue 56 - assumes you're using default table spacing
     */
    rowHeight?: number;

    /**
     * @remarks
     * Options to pass to the virtualizer. Useful to pass additional options to the virtualizer hook
     */
    virtualizeOptions?: VirtualizerOptions<HTMLTableElement, HTMLElement>;

    /**
     * @deprecated
     * The width of the table. Passed directly into `style`, so we are deprecating this in favor of just using `style` and CSS.
     */
    width?: React.CSSProperties['width'];
  };

/**
 * @remarks
 * This is the DataView Virtualized Table content component. This is used specifically for virtualized
 * tables. For regular tables, use `TableContent` instead.
 *
 * Note that for virtualization to work, the `VirtualizedTableContent` must overflow. As such `maxHeight`
 * should be set to a fixed height, or the table should be container in a parent container that restricts
 * its height.
 *
 * @example
 * ```tsx
 * // with a fixed height of 800px
 * import * as DataView from "@kui-contrib/data-view";
 * ...
 * <DataView.Root>
 *   <DataView.Toolbar>... </DataView.Toolbar>
 *   <DataView.VirtualizedTableContent maxHeight={800} />
 *   <DataView.Pagination />
 * </DataView.Root>
 * ```
 *
 * @example
 * ```tsx
 * // filling its container
 * import * as DataView from "@kui-contrib/data-view";
 * ...
 * <DataView.Root>
 *   <DataView.Toolbar>... </DataView.Toolbar>
 *   <Card style={{ height: 800 }}>
 *     <DataView.VirtualizedTableContent maxHeight="100%" />
 *   </Card>
 *   <DataView.Pagination />
 * </DataView.Root>
 * ```
 */
export function VirtualizedTableContent({
  className,
  countOffset = 0,
  height,
  maxHeight,
  measurementModeRows = 5,
  overscan = 5,
  rowHeight = DEFAULT_ROW_HEIGHT,
  stickyTableHeader = true,
  style,
  virtualizeOptions,
  width,
  ...props
}: VirtualizedTableContentProps) {
  const { table, totalCount } = useInnerDataViewContext();

  const tableContainerRef = React.useRef<HTMLTableElement>(null);
  const rowCount = table.getRowModel().rows.length;

  const virtualizerConfig = React.useMemo<TableVirtualizerConfig>(
    () => ({
      options: {
        count: (totalCount ?? rowCount) + countOffset,
        estimateSize: () => rowHeight,
        measureElement: getMeasureElement(),
        overscan,
        ...virtualizeOptions,
      } as TableVirtualizerConfig['options'],
      scrollElementRef: tableContainerRef,
    }),
    [countOffset, overscan, rowCount, rowHeight, totalCount, virtualizeOptions]
  );

  const { measured, setMeasurementRef } = useMeasureInitialColumnWidthsOnMount({
    measurementModeRows,
    scrollElementRef: tableContainerRef,
  });

  const stableStyle = React.useMemo(
    () => ({
      maxHeight,
      height,
      width,
      ...style,
    }),
    [maxHeight, height, width, style]
  );

  return (
    <>
      <CoreTable
        className={clsx(
          className,
          'relative grid [grid-template-rows:min-content] [scrollbar-gutter:stable]',
          '[&_tbody]:relative [&_tbody_tr]:absolute [&_th]:flex [&_thead]:grid [&_thead_tr]:flex [&_tr]:w-full [&_tr]:empty:hidden',
          FLEX_HEADER_HEIGHT_AS_MINIMUM
        )}
        ref={tableContainerRef}
        virtualizerConfig={virtualizerConfig}
        stickyTableHeader={stickyTableHeader}
        style={stableStyle}
        {...props}
      />
      {!measured && measurementModeRows && (
        <div
          aria-hidden="true"
          className="pointer-events-none invisible h-0 w-full overflow-hidden opacity-0"
          // @ts-expect-error - inert does not work without a truthy string value
          inert=" "
        >
          <CoreTable
            // Measures the full container width; the hook subtracts the real table's reserved
            // scrollbar-gutter width so the applied column widths never overflow horizontally.
            className={className}
            ref={setMeasurementRef}
            rowLimit={measurementModeRows}
            style={stableStyle}
            {...props}
          />
        </div>
      )}
    </>
  );
}
