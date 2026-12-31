// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import React from 'react';

import type {
  ColumnDef,
  ColumnFiltersState,
  Row,
  TableOptions,
  Updater,
} from '@tanstack/react-table';
import {
  getCoreRowModel,
  getExpandedRowModel,
  getFacetedRowModel,
  getFacetedUniqueValues,
  getFilteredRowModel,
  getPaginationRowModel,
  getSortedRowModel,
  useReactTable,
} from '@tanstack/react-table';

import { DefaultCell } from '../components/cells/DefaultCell';
import type { DataMode, DataViewState, IntentionalAny } from '../types';
import { filterFunctions } from '../utils';

const _getRowCanExpand = (row: Row<IntentionalAny>) =>
  row.subRows ? row.subRows.length > 0 : false;

const _getRowCanExpandAlways = () => true;

const _getRowId = (data: IntentionalAny, index?: number) =>
  (data && (data.id ?? data.uuid)) ?? String(index);

const _getSubRows = (data: IntentionalAny) => data?.subRows;

const coreRowModel = getCoreRowModel<IntentionalAny>();
const expandedRowModel = getExpandedRowModel<IntentionalAny>();
const filteredRowModel = getFilteredRowModel<IntentionalAny>();
const sortedRowModel = getSortedRowModel<IntentionalAny>();
const paginationRowModel = getPaginationRowModel<IntentionalAny>();
const facetedRowModel = getFacetedRowModel<IntentionalAny>();
const facetedUniqueValues = getFacetedUniqueValues<IntentionalAny>();

export const DEFAULT_COLUMN = {
  cell: DefaultCell,
  enableColumnFilter: false,
  enableSorting: false,
  enablePinning: true,
  minSize: 50,
  maxSize: 600,
} as const satisfies Partial<ColumnDef<unknown, unknown>>;

export function useCustomReactTable<TData>({
  columns,
  data,
  dataMode,
  reactTableOptions,
  renderCustomRowExpansion,
  state,
  totalCount,
}: {
  columns: ColumnDef<TData, IntentionalAny>[];
  data: TData[];
  dataMode: DataMode;
  /**
   * Override the inner `useReactTable` options
   */
  reactTableOptions?: Partial<TableOptions<TData>>;
  renderCustomRowExpansion: ((data: { row: Row<TData> }) => React.ReactNode) | undefined;
  state: DataViewState;
  totalCount: number | undefined;
}) {
  const onControlledColumnFiltersChange = React.useCallback(
    (updaterOrValue: Updater<ColumnFiltersState>) => {
      /**
       * ensure page index gets reset when filter changes, to ensure API doesnt accidentally
       * fetch a page with no data
       */
      state.pagination.goToFirstPage();
      state.columnFiltering.set(updaterOrValue);
    },
    [state.columnFiltering, state.pagination]
  );

  return useReactTable<TData>({
    columns,
    columnResizeMode: 'onChange',
    data,
    defaultColumn: DEFAULT_COLUMN,
    getCoreRowModel: coreRowModel,
    getExpandedRowModel: expandedRowModel,
    getRowId: _getRowId,
    getSubRows: _getSubRows,
    getRowCanExpand: renderCustomRowExpansion ? _getRowCanExpandAlways : _getRowCanExpand,
    filterFns: filterFunctions,
    getFilteredRowModel: filteredRowModel,
    getSortedRowModel: sortedRowModel,
    getPaginationRowModel: paginationRowModel,
    getFacetedRowModel: facetedRowModel,
    getFacetedUniqueValues: facetedUniqueValues,
    globalFilterFn: 'fuzzy',

    // controlled data-view will defer filtering, sorting, and pagination to the consumer
    manualFiltering: dataMode === 'manual',
    manualSorting: dataMode === 'manual',
    manualPagination: dataMode === 'manual' || dataMode === 'sort-filter-only',

    onColumnFiltersChange:
      dataMode === 'manual' ? onControlledColumnFiltersChange : state.columnFiltering.set,
    onColumnPinningChange: state.columnPinning.set,
    onColumnOrderChange: state.columnOrder.set,
    onColumnVisibilityChange: state.columnVisibility.set,
    onGlobalFilterChange: state.searchBar.set,
    onExpandedChange: state.expansion.set,
    onRowSelectionChange: state.rowSelection.set,
    onSortingChange: state.sorting.set,
    onPaginationChange: state.pagination.set,

    rowCount: totalCount,
    state: {
      columnFilters: state.columnFiltering.state,
      columnPinning: state.columnPinning.state,
      columnOrder: state.columnOrder.state,
      columnVisibility: state.columnVisibility.state,
      globalFilter: state.searchBar.state,
      expanded: state.expansion.state,
      rowSelection: state.rowSelection.state,
      sorting: state.sorting.state,
      pagination: state.pagination.state,
    },

    // custom options
    ...reactTableOptions,
  });
}
