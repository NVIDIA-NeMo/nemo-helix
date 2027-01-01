// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

'use client';

import type React from 'react';
import { useMemo } from 'react';

import type { Row, TableOptions } from '@tanstack/react-table';
import { clsx } from 'clsx';

import { Flex, type FlexProps } from '@nvidia/foundations-react-core';

import { useCustomReactTable } from '../hooks/useCustomReactTable';
import type { MakeColumns } from '../hooks/useMakeColumns';
import { useMakeColumns } from '../hooks/useMakeColumns';
import { DataViewContext } from '../state/context';
import type { useDataViewState } from '../state/useDataViewState';
import type { QueryStatus, WithDataViewDataMode } from '../types';

interface DataViewCommonProps<TData> {
  /**
   * If true, tooltips via the "title" attribute will be automatically added to cells. This will help
   * when cells are truncated.
   * @defaultValue true
   */
  autoCellTooltips?: boolean;
  /**
   * The data to display in the table.
   */
  data: TData[] | undefined;
  /**
   * A function that returns an array of column definitions. This function is called with a `ColumnHelper`
   * object that provides helper functions for creating columns.
   *
   * @example
   * ```tsx
   * <Root
   *   makeColumns={({ accessor }, { rowActionsColumn, rowExpansionColumn, rowSelectionColumn }) => [
   *     rowSelectionColumn(),
   *     rowExpansionColumn(),
   *     accessor("name", {
   *       header: "Name",
   *       cell: ({ row }) => <div>{row.original.name}</div>,
   *     }),
   *     rowActionsColumn({
   *       rowActions: (row) => [
   * 	  		 { asChild: true, children: <a href={row.original.href}>View Details</a>, slotStart: <Eye /> },
   *         { children: "Edit", onSelect: () => edit(row), slotStart: <Pencil /> },
   *         { children: "Delete", danger: true, onSelect: () => delete(row), slotStart: <Trash /> },
   *       ],
   *     }),
   *   ]}
   * />
   * ```
   */
  makeColumns: MakeColumns<TData>;
  /**
   * DataView is built on top of tanstack/react-table. You can use this prop to pass options to the
   * underlying react-table hook.
   */
  reactTableOptions?: Partial<TableOptions<TData>>;
  /**
   * Expands the functionality of row expansion by allowing a custom row expansion component to be
   * provided as an alternative to subRows. If both this and subRows are provided, both will be rendered.
   *
   * If you don't want this to be rendered for all rows, you can override `getRowCanExpand` in your
   * `reactTableOptions` to control when rows can expand based on your data.
   *
   * @example
   * ```tsx
   * <DataView
   *   reactTableOptions={{
   *     getRowCanExpand: (row) => row.status === "error"
   *   }}
   *   renderCustomRowExpansion={({ row }) => <ErrorDetails data={row.original} />}
   * >
   *   <DataView.TableContent />
   * </DataView>
   * ```
   */
  renderCustomRowExpansion?: (data: { row: Row<TData> }) => React.JSX.Element;
  /**
   * If provided, the table will display a loading or error state.
   */
  requestStatus?: QueryStatus;
  /**
   * The returned object from `useDataViewState`. This manages the state of the DataView.
   */
  state: ReturnType<typeof useDataViewState>;
  /**
   * The number of rows to display while loading.
   */
  loadingRows?: number;
}

export type DataViewProps<TData> = DataViewCommonProps<TData> & WithDataViewDataMode;

/**
 * The root component for the DataView. All DataView components should be rendered within this component.
 * This component provides the context for the DataView.
 *
 * @example
 * ```tsx
 * import * as DataView from "@kui-contrib/data-view";
 * ...
 * <DataView.Root>
 *   <DataView.Toolbar>
 *     <DataView.FilterMenu />
 *     <DataView.SearchBar />
 *     <DataView.PaginationStatus />
 *     <DataView.RefreshButton />
 *     <DataView.EditColumnsMenu />
 *     <DataView.BulkActions>
 *       {({ selectedRows }) => (
 *         <>
 *           <Button kind="tertiary" onClick={() => edit(selectedRows)}>Edit</Button>
 *           <Button color="danger" kind="tertiary" onClick={() => delete(selectedRows)}>Delete</Button>
 *         </>
 *       )}
 *     </DataView.BulkActions>
 *   </DataView.Toolbar>
 *   <DataView.AppliedFilters />
 *   <DataView.TableContent />
 *   <DataView.Pagination />
 * </DataView.Root>
 * ```
 */
export function Root<TData>({
  autoCellTooltips = true,
  className,
  children,
  data: _data,
  dataMode = 'auto',
  makeColumns,
  reactTableOptions,
  renderCustomRowExpansion,
  requestStatus,
  state,
  totalCount,
  loadingRows = 3,
  ...props
}: DataViewProps<TData> & FlexProps) {
  const isLoading = requestStatus === 'loading';
  const data = useMemo(
    () =>
      isLoading ? (Array.from({ length: loadingRows }, () => ({})) as TData[]) : (_data ?? []),
    [_data, isLoading, loadingRows]
  );
  const columns = useMakeColumns({
    makeColumns,
    overrideToLoadingCells: isLoading,
  });
  const resolvedTotalCount = dataMode === 'auto' ? undefined : totalCount;
  const table = useCustomReactTable({
    columns,
    data,
    dataMode,
    reactTableOptions,
    renderCustomRowExpansion,
    state,
    totalCount: resolvedTotalCount,
  });
  const tableState = table.getState();
  const isDataViewEmptyState =
    requestStatus !== 'loading' &&
    requestStatus !== 'error' &&
    (resolvedTotalCount === 0 || table.getRowModel().rows.length === 0);
  const isDataViewErrorState = requestStatus === 'error';
  const isDataViewLoadingState = requestStatus === 'loading';

  const contextValue = useMemo(
    () => ({
      autoCellTooltips,
      data,
      dataMode,
      isDataViewEmptyState,
      isDataViewErrorState,
      isDataViewLoadingState,
      renderCustomRowExpansion,
      requestStatus,
      state,
      table,
      totalCount: resolvedTotalCount,
    }),
    // oxlint-disable-next-line react-hooks/exhaustive-deps -- `table` is stable; column defs, options, and unmanaged sizing slices drive context invalidation
    [
      autoCellTooltips,
      columns,
      data,
      dataMode,
      isDataViewEmptyState,
      isDataViewErrorState,
      isDataViewLoadingState,
      reactTableOptions,
      renderCustomRowExpansion,
      requestStatus,
      state,
      table,
      tableState.columnSizing,
      tableState.columnSizingInfo,
      resolvedTotalCount,
    ]
  );

  return (
    <DataViewContext value={contextValue}>
      <Flex
        className={clsx('data-view-content text-primary w-full font-sans', className)}
        direction="col"
        data-testid="data-view-content"
        gap="density-sm"
        {...props}
      >
        {children}
      </Flex>
    </DataViewContext>
  );
}
