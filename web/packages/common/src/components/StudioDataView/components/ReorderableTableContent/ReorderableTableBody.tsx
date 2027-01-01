// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { horizontalListSortingStrategy, SortableContext, useSortable } from '@dnd-kit/sortable';
import {
  getCellTitle,
  type IntentionalAny,
  useInnerDataViewContext,
} from '@nemo/common/src/components/DataView';
import { getCellStyle } from '@nemo/common/src/components/DataView/internal/hooks/useResizableColumns';
import { getHeaderId } from '@nemo/common/src/components/DataView/internal/utils/header-utils';
import {
  getColumnOrder,
  getDragStyle,
  getPinnedEdgeClassName,
} from '@nemo/common/src/components/StudioDataView/components/ReorderableTableContent/utils';
import { TableBody, TableDataCell, TableRow } from '@nvidia/foundations-react-core';
import { type Cell, flexRender, type Row, type Table } from '@tanstack/react-table';
import classnames from 'classnames';
import { type ComponentProps, Fragment, type JSX, memo } from 'react';

type DataCellProps = ComponentProps<typeof TableDataCell>;

interface ReorderableTableBodyProps {
  rowLimit?: number;
}

interface InnerTableBodyProps extends ReorderableTableBodyProps {
  autoCellTooltips: boolean;
  highlightedRowId: string | number | undefined;
  isResizingColumn: boolean;
  renderCustomRowExpansion?: (data: { row: Row<IntentionalAny> }) => JSX.Element;
  table: Table<IntentionalAny>;
}

const SortableDataCell = ({
  columnId,
  style,
  ...props
}: DataCellProps & { columnId: string }): JSX.Element => {
  const { setNodeRef, ...sortable } = useSortable({ id: columnId });
  return (
    <TableDataCell
      ref={setNodeRef}
      // eslint-disable-next-line no-restricted-syntax -- drag transforms are dynamic
      style={{ ...getDragStyle(sortable), ...style }}
      {...props}
    />
  );
};

const InnerTableBody = memo(
  ({
    autoCellTooltips,
    highlightedRowId,
    renderCustomRowExpansion,
    rowLimit,
    table,
  }: InnerTableBodyProps): JSX.Element => {
    const { rows } = table.getRowModel();
    const columnOrder = getColumnOrder(table);

    const renderCell = (cell: Cell<IntentionalAny, unknown>, isFirstNonPrebuiltColumn: boolean) => {
      const { column, row } = cell;
      const cellProps: DataCellProps & { [key: `data-${string}`]: unknown } = {
        align: column.columnDef.meta?.alignment,
        className: classnames(
          'data-[pinned]:sticky data-[pinned]:z-10',
          'data-[within-subrow]:data-[first-non-prebuilt-column]:!pl-[var(--subrow-indent,var(--table-cell-inline-padding))]',
          getPinnedEdgeClassName(column)
        ),
        'data-first-non-prebuilt-column': isFirstNonPrebuiltColumn || undefined,
        'data-pinned': column.getIsPinned() || undefined,
        'data-within-subrow': row.depth > 0 || undefined,
        headers: getHeaderId(column.id),
        title: autoCellTooltips ? getCellTitle(cell) || undefined : undefined,
        style: getCellStyle({ column, disableAutoSizing: false }),
        children: flexRender(column.columnDef.cell, cell.getContext()),
      };
      return column.getIsPinned() ? (
        <TableDataCell key={cell.id} {...cellProps} />
      ) : (
        <SortableDataCell key={cell.id} columnId={column.id} {...cellProps} />
      );
    };

    return (
      <TableBody>
        {(rowLimit ? rows.slice(0, rowLimit) : rows).map((row) => {
          const cells = row.getVisibleCells();
          const firstNonPrebuiltCell = cells.find(
            ({ column }) => !column.columnDef.meta?._isPrebuiltColumn
          );
          return (
            <Fragment key={row.id}>
              <TableRow
                data-index={row.index}
                data-row-id={row.id}
                data-is-subrow={row.depth > 0 || undefined}
                data-has-subrow={row.subRows.length > 0 || undefined}
                data-highlight={(!!highlightedRowId && row.id === highlightedRowId) || undefined}
              >
                <SortableContext items={columnOrder} strategy={horizontalListSortingStrategy}>
                  {cells.map((cell) => renderCell(cell, cell === firstNonPrebuiltCell))}
                </SortableContext>
              </TableRow>
              {row.getIsExpanded() && renderCustomRowExpansion && (
                <TableRow>
                  <TableDataCell colSpan={cells.length}>
                    {renderCustomRowExpansion({ row })}
                  </TableDataCell>
                </TableRow>
              )}
            </Fragment>
          );
        })}
      </TableBody>
    );
  },
  (previous, next) =>
    next.isResizingColumn && previous.table.options.data === next.table.options.data
);
InnerTableBody.displayName = 'InnerTableBody';

export const ReorderableTableBody = ({ rowLimit }: ReorderableTableBodyProps): JSX.Element => {
  const { autoCellTooltips, renderCustomRowExpansion, state, table } = useInnerDataViewContext();
  return (
    <InnerTableBody
      autoCellTooltips={autoCellTooltips}
      highlightedRowId={state.rowHighlight.state}
      isResizingColumn={!!table.getState().columnSizingInfo.isResizingColumn}
      renderCustomRowExpansion={renderCustomRowExpansion}
      rowLimit={rowLimit}
      table={table}
    />
  );
};
