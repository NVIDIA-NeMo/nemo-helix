// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import * as DataView from '@nemo/common/src/components/DataView/internal';
import { DEFAULT_PAGE, DEFAULT_PAGE_SIZE } from '@nemo/common/src/constants/pagination';
import {
  DATA_VIEW_SEARCH_PARAMS as P,
  decodeColumnFiltersParam,
  encodeColumnFiltersParam,
} from '@nemo/common/src/hooks/useStudioDataViewState/columnFiltersParam';
import { useCallback, useMemo } from 'react';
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
   * Enable multi-column sort. When true, the `sort` URL param and the sorting state round-trip an
   * ordered, comma-separated list of fields (e.g. shift-click a second column header). Defaults to
   * false — single-sort, exactly as before.
   */
  multiSort?: boolean;
  /** Maps a filter column id to the API key it's emitted under (id used as-is when absent). Also
   * accepts a function `(id) => key | undefined` for dynamic ids, e.g. `latency_ms`→`latency_ms.mean`. */
  filterFieldMap?: Record<string, string> | ((id: string) => string | undefined);
  /**
   * Default tab. When set, the active tab is kept in the URL `tab` param (omitted while it equals
   * this default). When omitted, the tab stays in DataView's own state.
   */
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
  /** Search bar value for API queries. The DataView inputs already debounce, so this equals `searchBar.state`. */
  debouncedSearchBar: string;
  /** Column filters for API queries. The DataView inputs already debounce, so this equals `columnFiltering.state`. */
  debouncedColumnFilters: DataView.TanstackTable.ColumnFiltersState;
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
 * Opinionated React hook that derives DataView table state (pagination, sorting, search and column
 * filters) from the URL search params. The URL is the single source of truth: `state` is read from
 * it and every `set` writes to it, so the table survives reloads, can be shared or bookmarked, and
 * follows browser back/forward with no Effects mirroring one side into the other.
 *
 * Slices the URL does not own (column order, pinning, visibility, expansion, ...) stay in
 * {@link DataView.useDataViewState}.
 *
 * @param {UseStudioDataViewStateOptions} [options] - Accepts the options of DataView's
 *   useDataViewState except `pagination` and `sorting`, plus `defaultPage`, `defaultPageSize`,
 *   `defaultSort`, `multiSort` and `filterFieldMap`.
 *
 * @returns {StudioDataViewState} - DataView state backed by the URL, plus helper functions.
 *
 * @remarks
 * - Page numbers in the URL are 1-based, while DataView expects 0-based pageIndex.
 * - Sort in URL uses string format: "field" for ascending, "-field" for descending.
 * - defaultSort uses DataView's object format: { id: 'field', desc: boolean }.
 * - Changing sort, search or filters resets to the first page in the SAME URL write, so one user
 *   action produces one URL update and one request. react-router's functional `setSearchParams`
 *   reads render-time params, so two writes in one tick would drop the first: write once per handler.
 * - `searchBar.set` and `columnFiltering.set` write immediately. The DataView inputs
 *   (`DebouncedTextInput`) already debounce keystrokes before calling them.
 */
export const useStudioDataViewState = <FilterType = Record<string, unknown>>(
  options?: UseStudioDataViewStateOptions
): StudioDataViewState<FilterType> => {
  const {
    defaultPage = DEFAULT_PAGE,
    defaultPageSize = DEFAULT_PAGE_SIZE,
    defaultSort,
    multiSort = false,
    filterFieldMap,
    defaultTab,
    ...dataViewOptions
  } = options ?? {};

  // Slices the URL does not own. The four URL-owned slices of this state are never read.
  const base = DataView.useDataViewState({
    columnPinning: DEFAULT_COLUMN_PINNING,
    ...dataViewOptions,
  });
  const [searchParams, setSearchParams] = useSearchParams();

  const defaultSortEntries = defaultSort ?? EMPTY_SORT;
  const defaultSortString = encodeSorting(defaultSortEntries, multiSort);

  // --- Derive state from the URL -------------------------------------------------------------
  const pageIndex = parsePositive(searchParams.get(P.page), defaultPage) - 1;
  const pageSize = parsePositive(searchParams.get(P.pageSize), defaultPageSize);
  const sortParam = searchParams.get(P.sort);
  const search = searchParams.get(P.search) ?? '';
  const filtersParam = searchParams.get(P.filters);
  const syncsTab = defaultTab !== undefined;
  const urlTab = syncsTab ? (searchParams.get(P.tab) ?? defaultTab) : undefined;

  const paginationState = useMemo(() => ({ pageIndex, pageSize }), [pageIndex, pageSize]);
  const sortingState = useMemo(() => {
    const decoded = decodeSorting(sortParam, multiSort);
    return decoded.length ? decoded : defaultSortEntries;
  }, [sortParam, defaultSortEntries, multiSort]);
  const columnFiltersState = useMemo(() => decodeColumnFiltersParam(filtersParam), [filtersParam]);

  // --- Write to the URL ----------------------------------------------------------------------
  // `mutate` receives the previous params, so each setter derives its next value from them (this
  // is what lets TanStack's `prev => next` updaters work).
  const write = useCallback(
    (mutate: (next: URLSearchParams) => void) =>
      setSearchParams(
        (prev) => {
          const next = new URLSearchParams(prev);
          mutate(next);
          return next;
        },
        { replace: true }
      ),
    [setSearchParams]
  );
  const setPage = useCallback(
    (params: URLSearchParams, index: number) =>
      putParam(params, P.page, String(index + 1), String(defaultPage)),
    [defaultPage]
  );
  // Clear selection only when something is selected, so a search/filter change that has nothing to
  // clear doesn't trigger an extra render of every DataView child.
  const { state: rowSelection, set: setRowSelection } = base.rowSelection;
  const hasSelection = Object.keys(rowSelection).length > 0;
  const clearSelection = useCallback(() => {
    if (hasSelection) {
      setRowSelection({});
    }
  }, [hasSelection, setRowSelection]);

  const setPagination = useCallback(
    (next: Updater<DataView.TanstackTable.PaginationState>) =>
      write((params) => {
        const prev = {
          pageIndex: parsePositive(params.get(P.page), defaultPage) - 1,
          pageSize: parsePositive(params.get(P.pageSize), defaultPageSize),
        };
        const value = resolve(next, prev);
        setPage(params, value.pageIndex);
        putParam(params, P.pageSize, String(value.pageSize), String(defaultPageSize));
      }),
    [write, setPage, defaultPage, defaultPageSize]
  );
  const goToFirstPage = useCallback(() => write((params) => setPage(params, 0)), [write, setPage]);

  const setSorting = useCallback(
    (next: Updater<SortEntry[]>) =>
      write((params) => {
        const decoded = decodeSorting(params.get(P.sort), multiSort);
        const value = resolve(next, decoded.length ? decoded : defaultSortEntries);
        putParam(params, P.sort, encodeSorting(value, multiSort), defaultSortString ?? undefined);
        setPage(params, 0);
      }),
    [write, setPage, multiSort, defaultSortEntries, defaultSortString]
  );
  const setSearch = useCallback(
    (next: Updater<string>) => {
      write((params) => {
        putParam(params, P.search, resolve(next, params.get(P.search) ?? '') || null);
        setPage(params, 0);
      });
      clearSelection();
    },
    [write, setPage, clearSelection]
  );
  const setColumnFilters = useCallback(
    (next: Updater<DataView.TanstackTable.ColumnFiltersState>) => {
      write((params) => {
        const value = resolve(next, decodeColumnFiltersParam(params.get(P.filters)));
        putParam(params, P.filters, value.length ? encodeColumnFiltersParam(value) : null);
        setPage(params, 0);
      });
      clearSelection();
    },
    [write, setPage, clearSelection]
  );

  const { set: setBaseTab } = base.tab;
  const setTab = useCallback(
    (next: Updater<string | undefined>) => {
      if (syncsTab) {
        write((params) => {
          const value = resolve(next, params.get(P.tab) ?? defaultTab);
          putParam(params, P.tab, value ?? null, defaultTab);
          setPage(params, 0);
        });
      } else {
        setBaseTab(next);
      }
      clearSelection();
    },
    [syncsTab, defaultTab, write, setPage, setBaseTab, clearSelection]
  );

  /** Resets pagination to page 1 and clears row selection. */
  const resetPagination = useCallback(() => {
    goToFirstPage();
    clearSelection();
  }, [goToFirstPage, clearSelection]);

  /** Clears search and filters and returns to page 1 in ONE URL write. */
  const resetFilters = useCallback(() => {
    write((params) => {
      params.delete(P.search);
      params.delete(P.filters);
      setPage(params, 0);
    });
    clearSelection();
  }, [write, setPage, clearSelection]);

  // --- Compose the DataView state shape (slices keep stable identity between URL changes) -----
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

  // Convention-mapped API filter object.
  // The narrowing from TanStack's untyped `ColumnFiltersState` ({id: string, value: unknown}[])
  // to `Partial<FilterType>` happens here in one place, so call sites get a typed
  // `apiFilter.filter` and don't need their own `as` casts.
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
    // Already debounced by the DataView inputs; kept so consumers don't change.
    debouncedSearchBar: search,
    debouncedColumnFilters: columnFiltersState,
    apiFilter,
    resetFilters,
  };
};
