// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import React from 'react';

import {
  type Column,
  type ColumnDef,
  type ColumnHelper,
  createColumnHelper,
  type DisplayColumnDef,
} from '@tanstack/react-table';

import type { ButtonProps, CheckboxProps, DropdownProps } from '@nvidia/foundations-react-core';

import {
  LoadingCell,
  RowActionsCell,
  type RowActionsCellProps,
  RowExpansionCell,
  RowExpansionHeaderCell,
  RowSelectionCell,
  RowSelectionHeaderCell,
} from '../components/cells';
import type { FilterItem, IntentionalAny } from '../types';

export const ROW_SELECTION_COLUMN_ID = 'row-selection';
export const ROW_EXPANSION_COLUMN_ID = 'row-expansion';
export const ROW_ACTIONS_COLUMN_ID = 'row-actions';
export const PREBUILT_COLUMN_IDS = [
  ROW_ACTIONS_COLUMN_ID,
  ROW_EXPANSION_COLUMN_ID,
  ROW_SELECTION_COLUMN_ID,
];
/**
 * A set of helper pre-built columns that can be used to quickly create a table.
 * Includes:
 * - Row Actions - A column that renders a dropdown of actions for each row.
 * - Row Expansion - A column that renders a button to expand/collapse a row.
 * - Row Selection - A column that renders a checkbox to select a row.
 */
export const PREBUILT_COLUMNS = {
  rowActionsColumn,
  rowExpansionColumn,
  rowSelectionColumn,
};

export type MakeColumns<TData> = (
  columnHelper: ColumnHelper<TData>,
  prebuiltColumns: typeof PREBUILT_COLUMNS
) => ColumnDef<TData, IntentionalAny>[];

const DEFAULT_OPTION_BUILDER = (column: Column<IntentionalAny>): FilterItem[] =>
  Array.from(column.getFacetedUniqueValues().keys())
    .sort()
    .map((value) => ({ value }))
    .slice(0, 500);

/**
 * A helper hook to help process `makeColumns` into a set of columns that can be used in a table.
 * This hook provides pre-built columns for convenience, sets reasonable filter function defaults,
 * and handles auto-generating filter options for select filters.
 */
export function useMakeColumns<TData>({
  makeColumns,
  overrideToLoadingCells,
}: {
  makeColumns: MakeColumns<TData>;
  overrideToLoadingCells: boolean;
}) {
  const columnHelper = React.useMemo(() => createColumnHelper<TData>(), []);

  return React.useMemo(() => {
    const builtColumns = makeColumns(columnHelper, PREBUILT_COLUMNS);

    return builtColumns.map((col) => {
      if (overrideToLoadingCells && !PREBUILT_COLUMN_IDS.includes(col.id ?? '')) {
        col.cell = LoadingCell;
      }
      if (!overrideToLoadingCells && col.meta?.filter) {
        col.enableColumnFilter = true;
        if (col.meta.filter.type === 'text' && !col.filterFn) {
          col.filterFn = 'fuzzy';
        }
        if (col.meta.filter.type === 'multi-select' || col.meta.filter.type === 'single-select') {
          if (!col.filterFn) {
            col.filterFn =
              col.meta.filter.type === 'multi-select' ? 'multiSelect' : 'includesString';
          }
          if (!(col.meta.filter.options || col.meta.filter.optionsBuilder)) {
            col.meta.filter.optionsBuilder = DEFAULT_OPTION_BUILDER;
          }
        }
      }
      if (col.size !== undefined) {
        /**
         * Why set this instead of just checking columnDef.size?
         * If columnDef.size is not set, Tanstack Table will set a default size of 150px. We need to
         * be able to distinguish between a column that had its size set by the user and a column that
         * had its size set by Tanstack Table. We can't do that from the column definition alone.
         */
        if (col.meta) {
          col.meta._isSizeInitialized = true;
        } else {
          col.meta = { _isSizeInitialized: true };
        }
      }
      return col;
    });
  }, [makeColumns, columnHelper, overrideToLoadingCells]);
}

function rowActionsColumn<TData>(
  options?: Partial<DisplayColumnDef<TData>> & {
    cellProps?: Partial<DropdownProps>;
    rowActions?: RowActionsCellProps<TData>['rowActions'];
  }
): DisplayColumnDef<TData> {
  const { rowActions, cellProps, ...overrides } = options || {};
  return {
    id: ROW_ACTIONS_COLUMN_ID,
    cell: (ctx) => <RowActionsCell ctx={ctx} rowActions={rowActions} {...cellProps} />,
    header: () => <span className="sr-only">Row Actions</span>,
    enableColumnFilter: false,
    enableResizing: false,
    enableHiding: false,
    enablePinning: true,
    // 24px padding + 24px button
    size: 48,
    maxSize: 48,
    minSize: 48,
    meta: {
      alignment: 'center',
      _isPrebuiltColumn: true,
      _isSizeInitialized: true,
    },
    ...overrides,
  };
}

function rowExpansionColumn<TData>(
  options?: Partial<DisplayColumnDef<TData>> & {
    headerProps?: Partial<ButtonProps>;
    props?: Partial<ButtonProps>;
  }
): DisplayColumnDef<TData> {
  const { headerProps, props, ...overrides } = options || {};
  return {
    id: ROW_EXPANSION_COLUMN_ID,
    header: (ctx) => <RowExpansionHeaderCell ctx={ctx} {...headerProps} />,
    cell: (ctx) => <RowExpansionCell ctx={ctx} {...props} />,
    enableColumnFilter: false,
    enableResizing: false,
    enableHiding: false,
    enablePinning: true,
    // 24px padding + 24px button
    size: 48,
    maxSize: 48,
    minSize: 48,
    meta: {
      alignment: 'center',
      _isPrebuiltColumn: true,
      _isSizeInitialized: true,
    },
    ...overrides,
  };
}

function rowSelectionColumn<TData>(
  options?: Partial<DisplayColumnDef<TData>> & {
    headerProps?: Partial<CheckboxProps>;
    props?: Partial<CheckboxProps>;
  }
): DisplayColumnDef<TData> {
  const { headerProps, props, ...overrides } = options || {};
  return {
    id: ROW_SELECTION_COLUMN_ID,
    header: (ctx) => <RowSelectionHeaderCell ctx={ctx} {...headerProps} />,
    cell: (ctx) => <RowSelectionCell ctx={ctx} {...props} />,
    enableColumnFilter: false,
    enableResizing: false,
    enableHiding: false,
    enablePinning: true,
    // 16px checkbox + 24px padding
    size: 40,
    maxSize: 40,
    minSize: 40,
    meta: {
      alignment: 'center',
      _isPrebuiltColumn: true,
      _isSizeInitialized: true,
    },
    ...overrides,
  };
}
