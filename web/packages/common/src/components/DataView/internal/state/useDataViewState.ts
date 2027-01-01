// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

'use client';

import { useCallback, useState } from 'react';

import type {
  ColumnFiltersState,
  ColumnOrderState,
  ColumnPinningState,
  ColumnSort,
  ExpandedState,
  PaginationState,
  RowSelectionState,
  SortingState,
} from '@tanstack/react-table';

const DEFAULT_PAGE_SIZE = 25;

function usePaginationState(
  defaultState: Partial<PaginationState> & {
    paginationOptions?: number[];
  } = {}
) {
  const [newPage, setNewPage] = useState<PaginationState & { paginationOptions?: number[] }>({
    pageIndex: defaultState.pageIndex ?? 0,
    pageSize: defaultState.pageSize ?? (defaultState.paginationOptions?.[0] || DEFAULT_PAGE_SIZE),
    paginationOptions: defaultState.paginationOptions,
  });

  const goToFirstPage = useCallback(() => {
    setNewPage((p) => ({
      ...p,
      pageIndex: 0,
    }));
  }, []);
  return {
    isPageIndexDirty:
      defaultState.pageIndex !== undefined && newPage.pageIndex !== defaultState.pageIndex,
    isPageSizeDirty:
      defaultState.pageSize !== undefined && newPage.pageSize !== defaultState.pageSize,
    /**
     * @remarks
     * The page being currently rendered, 0 indexed
     */
    state: newPage,
    /**
     * @remarks
     * State setter for pagination state
     */
    set: setNewPage,
    /**
     * @remarks
     * Reset pagination to the first page
     */
    goToFirstPage,
  };
}

function useSortingState(defaultState?: Partial<ColumnSort>) {
  const [sortingState, setSorting] = useState<SortingState>(
    defaultState?.id !== undefined && defaultState?.desc !== undefined
      ? [{ id: defaultState.id, desc: defaultState.desc }]
      : []
  );
  return {
    /**
     * @remarks
     * The current sorting state
     */
    state: sortingState,
    /**
     * @remarks
     * State setter for the sorting state
     */
    set: setSorting,
  };
}

function useSearchBar(defaultState?: string) {
  const [searchFilter, setSearchFilter] = useState(defaultState ?? '');
  return {
    /**
     * @remarks
     * The value of the search bar
     */
    state: searchFilter,
    /**
     * @remarks
     * State setter for the search bar
     */
    set: setSearchFilter,
  };
}

function useColumnFilters(defaultState: ColumnFiltersState = []) {
  const [columnFilters, setColumnFilters] = useState(defaultState);
  return {
    /**
     * @remarks
     * The current column filters
     */
    state: columnFilters,
    /**
     * @remarks
     * State setter for the column filters
     */
    set: setColumnFilters,
  };
}

function useColumnOrder(defaultState: ColumnOrderState = []) {
  const [columnOrder, setColumnOrder] = useState(defaultState);
  return {
    /**
     * @remarks
     * The current column order
     */
    state: columnOrder,
    /**
     * @remarks
     * State setter for the column order
     */
    set: setColumnOrder,
  };
}

function useColumnPinning(defaultState: ColumnPinningState = {}) {
  const [columnPinning, setColumnPinning] = useState(defaultState);
  return {
    /**
     * @remarks
     * The current column pinning
     */
    state: columnPinning,
    /**
     * @remarks
     * State setter for the column pinning
     */
    set: setColumnPinning,
  };
}

function useColumnVisibility(defaultState: Record<string, boolean> = {}) {
  const [state, setColumnVisibility] = useState<Record<string, boolean>>(defaultState);
  return {
    /**
     * @remarks A mapping of column IDs determining column visibility
     */
    state,
    /**
     * @remarks A state setter for the column visibility map
     */
    set: setColumnVisibility,
  };
}

/**
 * @remarks
 * State for the currently expanded rows
 */
function useExpansion(defaultState?: ExpandedState) {
  const [state, set] = useState<ExpandedState>(defaultState || {});
  return {
    /**
     * @remarks
     * The currently expanded rows
     */
    state,
    /**
     * @remarks
     * A state setter for the currently expanded rows
     */
    set,
  };
}

function useRowHighlight(defaultState: string | undefined) {
  const [state, setRowHighlight] = useState<string | number | undefined>(defaultState);
  return {
    /**
     * @remarks The row id for the highlighted row, if any
     */
    state,
    /**
     * @remarks A state setter for the row highlight value
     */
    set: setRowHighlight,
  };
}

/**
 * @remarks
 * DataView may support multiple views - by default we have support for a 'table' or 'card' view.
 * If this is insufficient you can ignore/override the typing for this hook to accept any string
 * since this state just stores a string anyways.
 */
function useDisplayModeState(defaultState = 'table') {
  const [state, set] = useState(defaultState);
  return {
    /**
     * @remarks
     * A string - the current view
     */
    state,
    /**
     * @remarks
     * A state setter for the current view - typed for 'card' | 'table' but technically can store any
     * string value. If you are building your own view toggle you can override TS and use any string
     * value here that you'd like.
     */
    set,
  };
}

/**
 * @remarks
 * State for the currently selected tab. This is used in conjunction with the DataView.Tabs component.
 * Stores the current selected tab value.
 */
function useTab(defaultState?: string) {
  const [state, set] = useState(defaultState);
  return {
    /**
     * @remarks
     * The value of the currently selected tab
     */
    state,
    /**
     * @remarks
     * A state setter for the currently selected tab
     */
    set,
  };
}

/**
 * @remarks
 * State for the currently selected rows
 */
function useRowSelection() {
  const [state, set] = useState<RowSelectionState>({});
  return {
    /**
     * @remarks
     * The currently selected rows
     */
    state,
    /**
     * @remarks
     * A state setter for the currently selected rows
     */
    set,
  };
}

/**
 * @remarks
 * A hook to be used with the DataView component to manage state and access table state.
 *
 * @example
 * ```tsx
 * import * as DataView from "@kui-contrib/data-view";
 * ...
 * const tableState = DataView.useDataViewState()
 * ...
 * return <DataView.Root state={tableState} ... />
 * ```
 *
 * @example
 * ```tsx
 * // with default state
 * import * as DataView from "@kui-contrib/data-view";
 * ...
 * const tableState = DataView.useDataViewState({
 *   columnFilters: [{ id: 'name', value: 'John' }], // "name" column filtered by "John"
 *   columnOrder: [{ id: 'name', desc: true }], // "name" column sorted in descending order
 *   columnPinning: { left: ['123'] }, // "123" column pinned to the left
 *   columnVisibility: { abc: false }, // "abc" column hidden by default
 *   displayMode: 'card',
 *   pagination: { pageIndex: 2, pageSize: 11 },
 * })
 * ...
 * return <DataView.Root state={tableState} ... />
 * ```
 */
export function useDataViewState(defaultState?: {
  columnFilters?: ColumnFiltersState;
  columnOrder?: ColumnOrderState;
  columnPinning?: ColumnPinningState;
  columnVisibility?: Record<string, boolean>;
  displayMode?: 'card' | 'table';
  pagination?: Partial<PaginationState> & { paginationOptions?: number[] };
  expansion?: ExpandedState;
  rowHighlight?: string;
  searchBar?: string;
  sorting?: Partial<ColumnSort>;
  tab?: string;
}) {
  return {
    /**
     * @remarks
     * Applied column filters
     */
    columnFiltering: useColumnFilters(defaultState?.columnFilters),
    /**
     * @remarks
     * Applied column order
     */
    columnOrder: useColumnOrder(defaultState?.columnOrder),
    /**
     * @remarks
     * Applied column pinning
     */
    columnPinning: useColumnPinning(defaultState?.columnPinning),
    /**
     * @remarks
     * A mapping of columns determining if the column should be visible or not, and its state setter.
     */
    columnVisibility: useColumnVisibility(defaultState?.columnVisibility),
    /**
     * @remarks
     * The current "display mode" - data view supports card or table views by default but this is just
     * a string state so can be overridden with whatever value you'd like.
     */
    displayMode: useDisplayModeState(defaultState?.displayMode),
    /**
     * @remarks
     * The currently expanded rows and its state setter
     */
    expansion: useExpansion(defaultState?.expansion),
    /**
     * @remarks
     * Contains pagination information. Should be used in conjunction with `<DataView.Pagination />`
     */
    pagination: usePaginationState(defaultState?.pagination),
    /**
     * @remarks
     * The id of the highlighted row and its state setter.
     */
    rowHighlight: useRowHighlight(defaultState?.rowHighlight),
    /**
     * @remarks
     * The currently selected rows and its state setter
     */
    rowSelection: useRowSelection(),
    /**
     * @remarks
     * The current search bar value and its state setter
     */
    searchBar: useSearchBar(defaultState?.searchBar),
    /**
     * @remarks
     * Contains information about the currently sorted column, if one is sorted.
     */
    sorting: useSortingState(defaultState?.sorting),
    /**
     * @remarks
     * Contains information about the currently selected tab, if one is selected. This is set when
     * used in conjunction with `<DataView.Tabs />`
     */
    tab: useTab(defaultState?.tab),
  };
}
