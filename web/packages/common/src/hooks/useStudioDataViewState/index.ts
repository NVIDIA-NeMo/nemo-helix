// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import * as DataView from '@nemo/common/src/components/DataView/internal';
import { DEFAULT_PAGE, DEFAULT_PAGE_SIZE } from '@nemo/common/src/constants/pagination';
import {
  DATA_VIEW_SEARCH_PARAMS as PARAMS,
  decodeColumnFiltersParam,
  encodeColumnFiltersParam,
} from '@nemo/common/src/hooks/useStudioDataViewState/columnFiltersParam';
import { useCallback, useLayoutEffect, useMemo, useRef, useState } from 'react';
import { useSearchParams } from 'react-router';

const DEFAULT_COLUMN_PINNING = {
  left: ['row-selection'],
  right: ['row-actions'],
};

/**
 * Extract the options type from DataView.useDataViewState (excluding undefined)
 */
type DataViewStateOptions = NonNullable<Parameters<typeof DataView.useDataViewState>[0]>;

/**
 * Options for useStudioDataViewState hook.
 * Accepts the same options as DataView.useDataViewState, plus URL defaults.
 * Note: `pagination` and `sorting` are read from URL params, not from options.
 */
export interface UseStudioDataViewStateOptions extends Omit<
  DataViewStateOptions,
  'pagination' | 'sorting'
> {
  /** Default page number (1-based) when not specified in URL. Defaults to 1. */
  defaultPage?: number;
  /** Default page size when not specified in URL. Defaults to 50. */
  defaultPageSize?: number;
  /**
   * Default sorting when not specified in URL. Always an ordered list — a single-column default is
   * just an array of one. Uses the same format as DataView's sorting state.
   * Example: [{ id: 'created_at', desc: true }] for descending by created_at.
   */
  defaultSort?: SortEntry[];
  /**
   * Column filters applied when the URL has no `filters` param. Kept out of the URL until changed;
   * clearing every filter writes an empty `filters` param so the defaults stay off.
   */
  defaultColumnFilters?: DataView.TanstackTable.ColumnFiltersState;
  /**
   * Enable multi-column sort. When true, the `sort` URL param and the sorting state round-trip an
   * ordered, comma-separated list of fields (e.g. shift-click a second column header). Defaults to
   * false — single-sort, exactly as before.
   */
  multiSort?: boolean;
  /** Maps a filter column id to the API key it's emitted under (id used as-is when absent). Also
   * accepts a function `(id) => key | undefined` for dynamic ids, e.g. `latency_ms`→`latency_ms.mean`. */
  filterFieldMap?: Record<string, string> | ((id: string) => string | undefined);
  /** Default tab. When set, the active tab lives in the URL `tab` param. */
  defaultTab?: string;
}

interface SortEntry {
  id: string;
  desc: boolean;
}

// Stable empty-sort reference so the no-default case doesn't churn `urlSorting`'s memo each render.
const EMPTY_SORT: SortEntry[] = [];

const sortEntryToString = (entry: SortEntry): string => (entry.desc ? `-${entry.id}` : entry.id);

/** Encode sorting state to the URL `sort` value. Single-sort keeps only the primary column; multi-sort
 * emits the full ordered, comma-separated list. Returns null for no sort. */
const encodeSorting = (sortingState: SortEntry[], multiSort: boolean): string | null => {
  const active = multiSort ? sortingState : sortingState.slice(0, 1);
  return active.length ? active.map(sortEntryToString).join(',') : null;
};

/** Parse the URL `sort` value into ordered sort entries. Single-sort reads only the first field. */
const decodeSorting = (sortParam: string | null, multiSort: boolean): SortEntry[] => {
  if (!sortParam) {
    return [];
  }
  // Always split on comma so a stray multi-field URL is parsed field-by-field; in single-sort mode
  // keep only the first field rather than treating the whole comma string as one (malformed) id.
  const tokens = sortParam
    .split(',')
    .map((t) => t.trim())
    .filter(Boolean);
  const used = multiSort ? tokens : tokens.slice(0, 1);
  return used.map((t) => ({ id: t.startsWith('-') ? t.slice(1) : t, desc: t.startsWith('-') }));
};

/**
 * API filter object exposed by the hook. The `filter` shape is parameterized by
 * `FilterType` so consumers get type-checked filter keys and values without
 * needing `as` casts at the call site.
 *
 * Defaults to `Record<string, unknown>` for callers that don't supply a type.
 */
export interface ApiFilter<FilterType = Record<string, unknown>> {
  searchText?: string;
  filter?: Partial<FilterType>;
}

/**
 * Extended DataView state that includes helper functions for common table operations.
 */
export interface StudioDataViewState<FilterType = Record<string, unknown>>
  extends DataView.DataViewState {
  /**
   * Resets pagination to page 1 and clears row selection.
   * Call this when search/filter criteria change to ensure users see results from the beginning.
   */
  resetPagination: () => void;
  /**
   * Convention-mapped API filter object built from columnFilters and searchBar.
   * - `columnFilters` entries map to `filter` keys: `{id, value}` → `filter[id] = value`,
   *   unless a `filterFieldMap` entry remaps the id to a different API key.
   * - `searchBar` is exposed as `searchText` when non-empty. Consumers are responsible for
   *   mapping `searchText` onto the appropriate filter field (and wrapping it in an operator
   *   like `$like` if fuzzy matching is desired).
   */
  apiFilter: ApiFilter<FilterType>;
  /** Clears searchBar, columnFilters, and resets pagination. */
  resetFilters: () => void;
}

type Updater<T> = T | ((prev: T) => T);
const resolve = <T>(next: Updater<T>, prev: T): T =>
  typeof next === 'function' ? (next as (prev: T) => T)(prev) : next;

const parsePositive = (value: string | null, fallback: number): number => {
  const parsed = parseInt(value ?? '', 10);
  return Number.isNaN(parsed) || parsed < 1 ? fallback : parsed;
};

/** Set `key` to `value`; delete it when the value is null or equals the default. */
const putParam = (params: URLSearchParams, key: string, value: string | null, dflt?: string) =>
  value === null || value === dflt ? params.delete(key) : params.set(key, value);

/**
 * Derives DataView table state (pagination, sorting, search, column filters, tab) from the URL
 * search params. Setters write the URL; there are no Effects mirroring DataView state.
 *
 * Sort, search and filter changes reset the page in the same write.
 */
export const useStudioDataViewState = <FilterType = Record<string, unknown>>(
  options?: UseStudioDataViewStateOptions
): StudioDataViewState<FilterType> => {
  const {
    defaultPage = DEFAULT_PAGE,
    defaultPageSize = DEFAULT_PAGE_SIZE,
    defaultSort,
    defaultColumnFilters,
    multiSort = false,
    filterFieldMap,
    defaultTab,
    ...dataViewOptions
  } = options ?? {};

  // Only the slices the URL doesn't own are read from here.
  const base = DataView.useDataViewState({
    columnPinning: DEFAULT_COLUMN_PINNING,
    ...dataViewOptions,
  });
  const [searchParams, setSearchParams] = useSearchParams();

  const defaultSortString = encodeSorting(defaultSort ?? EMPTY_SORT, multiSort);
  const defaultFiltersString = defaultColumnFilters?.length
    ? encodeColumnFiltersParam(defaultColumnFilters)
    : null;

  const pageIndex = parsePositive(searchParams.get(PARAMS.page), defaultPage) - 1;
  const pageSize = parsePositive(searchParams.get(PARAMS.pageSize), defaultPageSize);
  const sortParam = searchParams.get(PARAMS.sort);
  const search = searchParams.get(PARAMS.search) ?? '';
  const filtersParam = searchParams.get(PARAMS.filters);
  const syncsTab = defaultTab !== undefined;
  const urlTab = syncsTab ? (searchParams.get(PARAMS.tab) ?? defaultTab) : undefined;

  const paginationState = useMemo(() => ({ pageIndex, pageSize }), [pageIndex, pageSize]);
  const sortingState = useMemo(() => {
    if (sortParam === '') {
      return EMPTY_SORT;
    }
    const decoded = decodeSorting(sortParam, multiSort);
    return decoded.length ? decoded : decodeSorting(defaultSortString, multiSort);
  }, [sortParam, defaultSortString, multiSort]);
  const columnFiltersState = useMemo(
    () => decodeColumnFiltersParam(filtersParam ?? defaultFiltersString),
    [filtersParam, defaultFiltersString]
  );

  // setSearchParams reads render-time params, so writes in one tick build on this instead. Refs
  // sync after commit so a discarded render cannot leak into them, and latestParams only follows
  // the router once the URL changes so an urgent render cannot reset a pending write.
  const setParams = useRef(setSearchParams);
  const latestParams = useRef(searchParams);
  const committedUrl = useRef(searchParams.toString());
  useLayoutEffect(() => {
    setParams.current = setSearchParams;
    const url = searchParams.toString();
    if (committedUrl.current !== url) {
      committedUrl.current = url;
      latestParams.current = searchParams;
    }
  }, [searchParams, setSearchParams]);
  const write = useCallback((mutate: (next: URLSearchParams) => void) => {
    const next = new URLSearchParams(latestParams.current);
    mutate(next);
    latestParams.current = next;
    setParams.current(next, { replace: true });
  }, []);
  const setPage = useCallback(
    (params: URLSearchParams, index: number) =>
      putParam(params, PARAMS.page, String(index + 1), String(defaultPage)),
    [defaultPage]
  );
  const { set: setRowSelection } = base.rowSelection;
  // Returning prev when already empty skips the render of every DataView child.
  const clearSelection = useCallback(
    () => setRowSelection((prev) => (Object.keys(prev).length ? {} : prev)),
    [setRowSelection]
  );

  // Selection belongs to one search/filter/tab combination, however the URL came to change.
  const selectionScope = JSON.stringify([search, filtersParam, urlTab]);
  const [clearedScope, setClearedScope] = useState(selectionScope);
  if (clearedScope !== selectionScope) {
    setClearedScope(selectionScope);
    clearSelection();
  }

  const setPagination = useCallback(
    (next: Updater<DataView.TanstackTable.PaginationState>) =>
      write((params) => {
        const prev = {
          pageIndex: parsePositive(params.get(PARAMS.page), defaultPage) - 1,
          pageSize: parsePositive(params.get(PARAMS.pageSize), defaultPageSize),
        };
        const value = resolve(next, prev);
        setPage(params, value.pageIndex);
        putParam(params, PARAMS.pageSize, String(value.pageSize), String(defaultPageSize));
      }),
    [write, setPage, defaultPage, defaultPageSize]
  );
  const goToFirstPage = useCallback(() => write((params) => setPage(params, 0)), [write, setPage]);

  const setSorting = useCallback(
    (next: Updater<SortEntry[]>) =>
      write((params) => {
        const current = params.get(PARAMS.sort);
        const decoded = decodeSorting(current, multiSort);
        const value = resolve(
          next,
          current === ''
            ? []
            : decoded.length
              ? decoded
              : decodeSorting(defaultSortString, multiSort)
        );
        const encoded = encodeSorting(value, multiSort);
        if (encoded === null && defaultSortString !== null) {
          params.set(PARAMS.sort, '');
        } else {
          putParam(params, PARAMS.sort, encoded, defaultSortString ?? undefined);
        }
        setPage(params, 0);
      }),
    [write, setPage, multiSort, defaultSortString]
  );
  const setSearch = useCallback(
    (next: Updater<string>) => {
      write((params) => {
        putParam(params, PARAMS.search, resolve(next, params.get(PARAMS.search) ?? '') || null);
        setPage(params, 0);
      });
    },
    [write, setPage]
  );
  const setColumnFilters = useCallback(
    (next: Updater<DataView.TanstackTable.ColumnFiltersState>) => {
      write((params) => {
        const value = resolve(
          next,
          decodeColumnFiltersParam(params.get(PARAMS.filters) ?? defaultFiltersString)
        );
        const encoded = value.length ? encodeColumnFiltersParam(value) : null;
        if (encoded === null && defaultFiltersString !== null) {
          params.set(PARAMS.filters, '');
        } else {
          putParam(params, PARAMS.filters, encoded, defaultFiltersString ?? undefined);
        }
        setPage(params, 0);
      });
    },
    [write, setPage, defaultFiltersString]
  );

  const { set: setBaseTab } = base.tab;
  const setTab = useCallback(
    (next: Updater<string | undefined>) => {
      if (syncsTab) {
        write((params) => {
          const value = resolve(next, params.get(PARAMS.tab) ?? defaultTab);
          putParam(params, PARAMS.tab, value ?? null, defaultTab);
          setPage(params, 0);
        });
      } else {
        setBaseTab(next);
        clearSelection();
      }
    },
    [syncsTab, defaultTab, write, setPage, setBaseTab, clearSelection]
  );

  const resetPagination = useCallback(() => {
    goToFirstPage();
    clearSelection();
  }, [goToFirstPage, clearSelection]);

  const resetFilters = useCallback(() => {
    write((params) => {
      params.delete(PARAMS.search);
      if (defaultFiltersString === null) {
        params.delete(PARAMS.filters);
      } else {
        params.set(PARAMS.filters, '');
      }
      setPage(params, 0);
    });
    clearSelection();
  }, [write, setPage, clearSelection, defaultFiltersString]);

  const pagination = useMemo(
    () => ({
      state: paginationState,
      set: setPagination as DataView.DataViewState['pagination']['set'],
      goToFirstPage,
      isPageIndexDirty: pageIndex !== defaultPage - 1,
      isPageSizeDirty: pageSize !== defaultPageSize,
    }),
    [
      paginationState,
      setPagination,
      goToFirstPage,
      pageIndex,
      pageSize,
      defaultPage,
      defaultPageSize,
    ]
  );
  const sorting = useMemo(
    () => ({ state: sortingState, set: setSorting as DataView.DataViewState['sorting']['set'] }),
    [sortingState, setSorting]
  );
  const searchBar = useMemo(
    () => ({ state: search, set: setSearch as DataView.DataViewState['searchBar']['set'] }),
    [search, setSearch]
  );
  const columnFiltering = useMemo(
    () => ({
      state: columnFiltersState,
      set: setColumnFilters as DataView.DataViewState['columnFiltering']['set'],
    }),
    [columnFiltersState, setColumnFilters]
  );

  const tab = useMemo(
    () => ({
      state: syncsTab ? urlTab : base.tab.state,
      set: setTab as DataView.DataViewState['tab']['set'],
    }),
    [syncsTab, urlTab, base.tab.state, setTab]
  );

  // The one place TanStack's untyped filter state is narrowed to `Partial<FilterType>`.
  const apiFilter = useMemo<ApiFilter<FilterType>>(() => {
    const result: ApiFilter<FilterType> = {};

    if (search) {
      result.searchText = search;
    }

    if (columnFiltersState.length > 0) {
      result.filter = Object.fromEntries(
        columnFiltersState
          .filter((f) => {
            if (f.value === undefined || f.value === '') {
              return false;
            }
            if (
              typeof f.value === 'object' &&
              f.value !== null &&
              Object.keys(f.value).length === 0
            ) {
              return false;
            }
            return true;
          })
          .map((f) => {
            const mappedKey =
              typeof filterFieldMap === 'function' ? filterFieldMap(f.id) : filterFieldMap?.[f.id];
            return [mappedKey ?? f.id, f.value];
          })
      ) as Partial<FilterType>;
    }

    return result;
  }, [search, columnFiltersState, filterFieldMap]);

  return {
    ...base,
    pagination,
    sorting,
    searchBar,
    columnFiltering,
    tab,
    resetPagination,
    apiFilter,
    resetFilters,
  };
};
