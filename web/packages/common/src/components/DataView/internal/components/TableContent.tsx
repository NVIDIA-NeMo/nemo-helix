// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import React from 'react';

import {
  type ColumnFiltersState,
  type ColumnOrderState,
  type ColumnPinningState,
  type ColumnSizingState,
  flexRender,
  type Row,
  type Table as TanstackTable,
  type VisibilityState,
} from '@tanstack/react-table';
import {
  useVirtualizer,
  type VirtualItem,
  type Virtualizer,
  type VirtualizerOptions,
} from '@tanstack/react-virtual';
import clsx from 'clsx';

import {
  TableBody as KuiTableBody,
  TableDataCell,
  TableHead,
  TableRoot,
  type TableRootProps,
  TableRow,
} from '@nvidia/foundations-react-core';

import { StatusResult, type StatusResultProps } from './StatusResult';
import { TableColumnHeader } from './TableColumnHeader';
import { getCellStyle, getColumnWidths } from '../hooks/resizeable-columns';
import { useInnerDataViewContext } from '../state/context';
import { getCellTitle } from '../utils/cell-utils';
import { getHeaderId } from '../utils/header-utils';

const TABLE_VARIABLES = {
  '--subrow-indent': 'var(--spacing-density-3xl)',
} satisfies React.CSSProperties;

/** Virtualizer inputs built by `VirtualizedTableContent` and consumed by `VirtualizedTableBody`. */
export interface TableVirtualizerConfig {
  options: Omit<VirtualizerOptions<HTMLTableElement, HTMLElement>, 'getScrollElement'>;
  scrollElementRef: React.RefObject<HTMLTableElement | null>;
}

export interface TableContentProps
  extends TableRootProps, Pick<StatusResultProps, 'renderEmptyState' | 'renderErrorState'> {
  /**
   * @remarks
   * If true, every column declaring `meta.filter` also renders a filter control in its column
   * header, so a column can be filtered without opening the toolbar `FilterMenu`.
   *
   * Both surfaces read the same `meta.filter` definition and write to the same `columnFiltering`
   * state, so they stay in sync with each other and with `AppliedFilters` — render whichever
   * combination suits your table.
   *
   * Opt a single column in or out with `meta.filter.showInHeader`.
   *
   * @defaultValue false
   */
  showColumnHeaderFilters?: boolean;
  /**
   * @remarks
   * If provided limits rendering to the number of rows passed.
   */
  rowLimit?: number;
  /**
   * @remarks
   * This is a slot for the status result component which is responsible for rendering the empty
   * state and error state.
   *
   * Control only the empty state with `renderEmptyState` and only the error state with `renderErrorState`.
   * Use this prop to fully control the status result.
   *
   * @defaultValue
   * ```tsx
   * <StatusResult
   *   renderEmptyState={renderEmptyState}
   *   renderErrorState={renderErrorState}
   * />
   * ```
   */
  slotStatusResult?: React.JSX.Element;
  /**
   * @remarks
   * If true, the table header will be sticky.
   * @defaultValue false
   */
  stickyTableHeader?: boolean;
  /** @internal */
  virtualizerConfig?: TableVirtualizerConfig;
}

/**
 * @remarks
 * This is the DataView Table content component. For virtualized tables, use `VirtualizedTableContent` instead.
 *
 * @example
 * ```tsx
 * import * as DataView from "@kui-contrib/data-view";
 * ...
 * <DataView.Root>
 *   <DataView.Toolbar>... </DataView.Toolbar>
 *   <DataView.TableContent />
 *   <DataView.Pagination />
 * </DataView.Root>
 * ```
 */
export const TableContent = React.memo(
  React.forwardRef<HTMLTableElement, TableContentProps>(
    (
      {
        className,
        showColumnHeaderFilters = false,
        rowLimit,
        renderEmptyState,
        renderErrorState,
        slotStatusResult,
        style,
        stickyTableHeader = false,
        virtualizerConfig,
        ...props
      },
      ref
    ) => {
      const {
        autoCellTooltips,
        isDataViewEmptyState,
        isDataViewErrorState,
        renderCustomRowExpansion,
        state,
        table,
        totalCount,
      } = useInnerDataViewContext();
      const tableState = table.getState();
      const hasPinnedColumns = Object.keys(state.columnPinning.state).length > 0;
      const columnSizing = tableState.columnSizing;
      const tableColumns = table.getAllColumns();
      const isVirtualized = Boolean(virtualizerConfig);
      const headerRowCount = isVirtualized ? table.getHeaderGroups().length : 0;
      const rowModelRows = table.getRowModel().rows;
      const expandedCustomRowCount =
        isVirtualized && renderCustomRowExpansion
          ? rowModelRows.reduce((count, row) => count + (row.getIsExpanded() ? 1 : 0), 0)
          : 0;
      const totalRowCount =
        isDataViewEmptyState || isDataViewErrorState
          ? 0
          : (totalCount ?? rowModelRows.length) + expandedCustomRowCount;
      const columnWidths = React.useMemo(() => {
        return getColumnWidths({
          columnSizing,
          columns: tableColumns,
          disableAutoSizing: hasPinnedColumns,
        });
        // oxlint-disable-next-line react-hooks/exhaustive-deps -- TODO(lint-migration)
      }, [hasPinnedColumns, columnSizing, tableColumns.length]);
      if (state.displayMode.state !== 'table') {
        return null;
      }
      return (
        <div className="min-h-fit w-full overflow-auto">
          <TableRoot
            aria-rowcount={isVirtualized ? totalRowCount + headerRowCount : undefined}
            className={clsx(
              className,
              'w-full overflow-auto',
              virtualizerConfig && 'nv-table-root--show-last-row-divider',
              '[--row-bg:var(--background-color-surface-base)] [&_tbody_tr]:data-[is-subrow]:[--row-bg:var(--background-color-surface-raised)]',
              '[--row-bg-highlight:color-mix(in_srgb,var(--row-bg),var(--text-color-primary)_15%)] [--row-bg-hover:color-mix(in_srgb,var(--row-bg),var(--text-color-primary)_8%)]',
              '[&_tbody_tr]:data-[is-subrow]:bg-[var(--row-bg)] [&_thead,&_thead_th,td]:bg-[var(--row-bg)]',
              '[&_tbody_tr]:hover:[&,&>td]:bg-[var(--row-bg-hover)]',
              '[&_tbody_tr]:data-[highlight]:[&,&>td]:bg-[var(--row-bg-highlight)]'
            )}
            ref={ref}
            role={isVirtualized ? 'table' : undefined}
            style={{ ...TABLE_VARIABLES, ...columnWidths, ...style }}
            {...props}
          >
            <MemoizedTableHead
              autoCellTooltips={autoCellTooltips}
              showColumnHeaderFilters={showColumnHeaderFilters}
              isVirtualized={isVirtualized}
              stickyTableHeader={stickyTableHeader}
              table={table}
              columnPinning={tableState.columnPinning}
              columnVisibility={tableState.columnVisibility}
              columnOrder={tableState.columnOrder}
              columnSizing={tableState.columnSizing}
              columnFilters={tableState.columnFilters}
            />
            {!(isDataViewEmptyState || isDataViewErrorState) &&
              (virtualizerConfig ? (
                <VirtualizedTableBody
                  options={virtualizerConfig.options}
                  scrollElementRef={virtualizerConfig.scrollElementRef}
                  table={table}
                />
              ) : (
                <TableBody table={table} rowLimit={rowLimit} />
              ))}
          </TableRoot>
          {slotStatusResult ?? (
            <StatusResult renderEmptyState={renderEmptyState} renderErrorState={renderErrorState} />
          )}
        </div>
      );
    }
  )
);

TableContent.displayName = 'TableContent';

/**
 * @deprecated This component is being renamed to `TableContent`. Replace with `TableContent`.
 */
export const Table = TableContent;

/********************
 * Table Head
 ********************/

interface TableHeadBlockProps {
  autoCellTooltips: boolean;
  showColumnHeaderFilters: boolean;
  isVirtualized: boolean;
  stickyTableHeader: boolean;
  table: TanstackTable<unknown>;
  /** Column state slices — `table` is stable, so these drive `React.memo` invalidation. */
  columnPinning: ColumnPinningState;
  columnVisibility: VisibilityState;
  columnOrder: ColumnOrderState;
  columnSizing: ColumnSizingState;
  /** Keeps the header filter controls in sync with the active filters. */
  columnFilters: ColumnFiltersState;
}

const MemoizedTableHead = React.memo(function MemoizedTableHead({
  autoCellTooltips,
  showColumnHeaderFilters,
  isVirtualized,
  stickyTableHeader,
  table,
}: TableHeadBlockProps) {
  return (
    <TableHead
      className={clsx(stickyTableHeader && 'sticky top-0 z-10')}
      role={isVirtualized ? 'rowgroup' : undefined}
    >
      {table.getHeaderGroups().map((headerGroup, headerIndex) => (
        <TableRow
          aria-rowindex={isVirtualized ? headerIndex + 1 : undefined}
          key={headerGroup.id}
          role={isVirtualized ? 'row' : undefined}
        >
          {headerGroup.headers.map((header) => (
            <TableColumnHeader
              automaticTitles={autoCellTooltips}
              showColumnHeaderFilters={showColumnHeaderFilters}
              className={clsx(
                'relative',
                header.column.getIsLastColumn('left') &&
                  'shadow-[inset_-4px_0_4px_-4px_var(--color-gray-400)]',
                header.column.getIsFirstColumn('right') &&
                  'shadow-[inset_4px_0_4px_-4px_var(--color-gray-400)]'
              )}
              header={header}
              key={header.id}
              role={isVirtualized ? 'columnheader' : undefined}
              style={getCellStyle({
                column: header.column,
                // when a table is virtualized columns cannot be auto-sized to their content - in that case we
                // fallback to react-table's system for sizing
                disableAutoSizing: isVirtualized,
              })}
            />
          ))}
        </TableRow>
      ))}
    </TableHead>
  );
});
MemoizedTableHead.displayName = 'MemoizedTableHead';

/********************
 * Table Body
 ********************/

interface BodyProps {
  /**
   * If true, tooltips will be automatically added to cells.
   */
  autoCellTooltips?: boolean;
  highlightedRowId?: string | number;
  isResizingColumn?: boolean;
  /**
   * If passed limits rendering to the number of rows passed.
   */
  rowLimit?: number;
  renderCustomRowExpansion: ((data: { row: Row<unknown> }) => React.JSX.Element) | undefined;
  table: TanstackTable<unknown>;
  /**
   * @remarks
   * If provided the body will be rendered using the virtualizer.
   */
  virtualizer?: Virtualizer<HTMLTableElement, HTMLElement>;
}

function TableBody(
  props: Omit<BodyProps, 'highlightedRowId' | 'isResizingColumn' | 'renderCustomRowExpansion'>
) {
  const { autoCellTooltips, renderCustomRowExpansion, table, state } = useInnerDataViewContext();
  const isResizingColumn = Boolean(
    table.getState().columnSizingInfo.isResizingColumn && !props.virtualizer
  );
  const highlightedRowId = state.rowHighlight.state;
  return (
    <MemoizedBody
      autoCellTooltips={autoCellTooltips}
      highlightedRowId={highlightedRowId}
      isResizingColumn={isResizingColumn}
      renderCustomRowExpansion={renderCustomRowExpansion}
      {...props}
    />
  );
}

function VirtualizedTableBody({
  options,
  scrollElementRef,
  table,
}: {
  options: TableVirtualizerConfig['options'];
  scrollElementRef: React.RefObject<HTMLTableElement | null>;
  table: TanstackTable<unknown>;
}) {
  const { autoCellTooltips, renderCustomRowExpansion, state } = useInnerDataViewContext();
  const virtualizer = useVirtualizer({
    ...options,
    getScrollElement: () => scrollElementRef.current,
  });

  return (
    <InnerTableBody
      autoCellTooltips={autoCellTooltips}
      highlightedRowId={state.rowHighlight.state}
      renderCustomRowExpansion={renderCustomRowExpansion}
      table={table}
      virtualizer={virtualizer}
    />
  );
}

/**
 * Skips re-rendering the table body while actively resizing columns, without
 * unmounting and remounting the `<tbody>`.
 */
const MemoizedBody = React.memo(
  InnerTableBody,
  (prev, next) =>
    next.isResizingColumn === true && prev.table.options.data === next.table.options.data
);

function InnerTableBody({
  autoCellTooltips,
  highlightedRowId,
  renderCustomRowExpansion,
  rowLimit,
  table,
  virtualizer,
}: BodyProps) {
  const { rows } = table.getRowModel();
  const tableState = table.getState();

  // Create a stable measureElementRef callback function to prevent infinite updates
  const measureElementRef = React.useCallback(
    (node: HTMLElement | null) => {
      if (node && virtualizer) {
        virtualizer.measureElement(node);
      }
    },
    [virtualizer]
  );

  const rowsToRender = virtualizer
    ? virtualizer.getVirtualItems()
    : rowLimit
      ? rows.slice(0, rowLimit)
      : rows;

  const isVirtualized = Boolean(virtualizer);
  const headerRowCount = isVirtualized ? table.getHeaderGroups().length : 0;
  const expandedBeforeIndex =
    isVirtualized && renderCustomRowExpansion
      ? rows.reduce<number[]>((acc, _row, rowIndex) => {
          const previous = rowIndex === 0 ? 0 : (acc[rowIndex - 1] ?? 0);
          const previousRow = rowIndex === 0 ? undefined : rows[rowIndex - 1];
          acc.push(previous + (previousRow?.getIsExpanded() ? 1 : 0));
          return acc;
        }, [])
      : undefined;

  const columnRenderData = React.useMemo(() => {
    const map = new Map<string, ColumnRenderData>();
    let firstNonPrebuiltId: string | undefined;
    for (const column of table.getVisibleLeafColumns()) {
      const isPrebuilt = !!column.columnDef.meta?._isPrebuiltColumn;
      if (!(firstNonPrebuiltId || isPrebuilt)) {
        firstNonPrebuiltId = column.id;
      }
      map.set(column.id, {
        isLastColumnLeft: column.getIsLastColumn('left'),
        isFirstColumnRight: column.getIsFirstColumn('right'),
        isPinned: column.getIsPinned(),
        cellStyle: getCellStyle({ column, disableAutoSizing: isVirtualized }),
        headerId: getHeaderId(column.id),
        alignment: column.columnDef.meta?.alignment,
        isPrebuilt,
      });
    }
    return { byId: map, firstNonPrebuiltId };
    // oxlint-disable-next-line react-hooks/exhaustive-deps -- TODO(lint-migration)
  }, [
    table,
    isVirtualized,
    tableState.columnPinning,
    tableState.columnVisibility,
    tableState.columnOrder,
    tableState.columnSizing,
  ]);

  return (
    <KuiTableBody
      role={isVirtualized ? 'rowgroup' : undefined}
      style={
        virtualizer && {
          height: `${virtualizer.getTotalSize()}px`, // Tells scrollbar how big the table is
        }
      }
    >
      {rowsToRender.map((item) => {
        const row = virtualizer ? rows[item.index] : (item as Row<unknown>);
        if (!row) {
          return null;
        }
        const isSelected = !!highlightedRowId && row.id === highlightedRowId;
        const rowIndex = isVirtualized
          ? headerRowCount + item.index + (expandedBeforeIndex?.[item.index] ?? 0) + 1
          : undefined;
        return (
          <TableBodyRow
            key={row.id ?? item.index}
            row={row}
            index={item.index}
            rowIndex={rowIndex}
            isVirtualized={isVirtualized}
            start={virtualizer ? (item as VirtualItem).start : undefined}
            isSelected={isSelected}
            isExpanded={row.getIsExpanded()}
            autoCellTooltips={autoCellTooltips}
            renderCustomRowExpansion={renderCustomRowExpansion}
            measureElementRef={virtualizer ? measureElementRef : undefined}
            columnRenderData={columnRenderData}
            isRowSelected={row.getIsSelected()}
            isSomeSubRowsSelected={row.getIsSomeSelected()}
            isAllSubRowsSelected={row.getIsAllSubRowsSelected()}
          />
        );
      })}
    </KuiTableBody>
  );
}

interface ColumnRenderData {
  isLastColumnLeft: boolean;
  isFirstColumnRight: boolean;
  isPinned: false | 'left' | 'right';
  cellStyle: React.CSSProperties;
  headerId: string;
  alignment: React.ComponentProps<typeof TableDataCell>['align'];
  isPrebuilt: boolean;
}

interface ColumnRenderDataMap {
  byId: Map<string, ColumnRenderData>;
  firstNonPrebuiltId: string | undefined;
}

interface TableBodyRowProps {
  row: Row<unknown>;
  index: number;
  rowIndex: number | undefined;
  isVirtualized: boolean;
  start: number | undefined;
  isSelected: boolean;
  isExpanded: boolean;
  isRowSelected: boolean;
  isSomeSubRowsSelected: boolean;
  isAllSubRowsSelected: boolean;
  autoCellTooltips?: boolean;
  renderCustomRowExpansion: ((data: { row: Row<unknown> }) => React.JSX.Element) | undefined;
  measureElementRef: ((node: HTMLElement | null) => void) | undefined;
  columnRenderData: ColumnRenderDataMap;
}

const TableBodyRow = React.memo(function TableBodyRow({
  row,
  index,
  rowIndex,
  isVirtualized,
  start,
  isSelected,
  isExpanded,
  autoCellTooltips,
  renderCustomRowExpansion,
  measureElementRef,
  columnRenderData,
}: TableBodyRowProps) {
  const isSubrow = (row.depth && row.depth > 0) || undefined;
  return (
    <>
      <TableRow
        aria-rowindex={rowIndex}
        data-index={index}
        data-is-subrow={isSubrow}
        data-has-subrow={(row.subRows.length && row.subRows.length > 0) || undefined}
        data-highlight={isSelected || undefined}
        ref={measureElementRef}
        role={isVirtualized ? 'row' : undefined}
        style={
          start === undefined
            ? undefined
            : {
                // must stay a `style` (not a CSS var) because it changes on scroll
                transform: `translateY(${start}px)`,
              }
        }
      >
        {row.getVisibleCells().map((cell) => {
          const meta = columnRenderData.byId.get(cell.column.id);
          if (!meta) {
            return null;
          }
          return (
            <TableDataCell
              align={meta.alignment}
              className={clsx(
                'data-[pinned]:sticky data-[pinned]:z-10',
                'data-[within-subrow]:data-[first-non-prebuilt-column]:!pl-[var(--subrow-indent,var(--table-cell-inline-padding))]',
                meta.isLastColumnLeft && 'shadow-[inset_-4px_0_4px_-4px_var(--color-gray-400)]',
                meta.isFirstColumnRight && 'shadow-[inset_4px_0_4px_-4px_var(--color-gray-400)]'
              )}
              data-first-non-prebuilt-column={
                columnRenderData.firstNonPrebuiltId === cell.column.id || undefined
              }
              data-pinned={meta.isPinned || undefined}
              data-within-subrow={isSubrow}
              headers={meta.headerId}
              key={cell.id}
              role={isVirtualized ? 'cell' : undefined}
              title={autoCellTooltips ? getCellTitle(cell) || undefined : undefined}
              style={meta.cellStyle}
            >
              {flexRender(cell.column.columnDef.cell, cell.getContext())}
            </TableDataCell>
          );
        })}
      </TableRow>
      {isExpanded && renderCustomRowExpansion && (
        <TableRow
          aria-rowindex={rowIndex === undefined ? undefined : rowIndex + 1}
          role={isVirtualized ? 'row' : undefined}
        >
          <TableDataCell
            colSpan={row.getVisibleCells().length}
            role={isVirtualized ? 'cell' : undefined}
          >
            {renderCustomRowExpansion({ row })}
          </TableDataCell>
        </TableRow>
      )}
    </>
  );
});
TableBodyRow.displayName = 'TableBodyRow';
