// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import type { Cell, RowData } from '@tanstack/react-table';

import type { DataViewColumnFilterDef } from './components/FilterMenu/types';
import type { PREBUILT_COLUMN_IDS, PREBUILT_COLUMNS } from './hooks/useMakeColumns';
import type { useDataViewState } from './state/useDataViewState';
import type { DataViewFilterFns } from './utils';

/**
 * Re-export types from react-table to avoid consumers needing to import from react-table directly
 * under the `TanstackTable` namespace.
 */
export type * as TanstackTable from '@tanstack/react-table';

export type { FilterItem, FilterValue } from './components/FilterMenu/types';

/**
 * Use this type to indicate that a value is a placeholder and should be replaced with a proper type.
 * Not meant to just replace `any` - we should use `any` in appropriate places instead of TSFixMe.
 */

// oxlint-disable-next-line typescript/no-explicit-any -- TODO(lint-migration)
export type TSFixMe = any;

/**
 * Use this type to indicate that a value is intentionally `any` and should not be changed.
 */

// oxlint-disable-next-line typescript/no-explicit-any -- TODO(lint-migration)
export type IntentionalAny = any;

/**
 * The status a request might be in that should be reflected in the UI
 */
export type QueryStatus = 'loading' | 'error' | 'success';

/**
 * Use these types to ensure you are using the correct prebuilt columns and column ids.
 */
export type PrebuiltColumns = typeof PREBUILT_COLUMNS;
export type PrebuiltColumnIds = typeof PREBUILT_COLUMN_IDS;

export type DataViewState = ReturnType<typeof useDataViewState>;

export type WithDataViewDataMode =
  | {
      /**
       * Describes how your data is managed.
       *
       * If you have all the data client side, you probably want:
       * - `auto` - The DataView will manage sorting, filtering, and pagination.
       * - `sort-filter-only` - The DataView will manage sorting and filtering, but not pagination.
       *
       * If you are fetching data from an API, you probably want:
       * - `manual` - The DataView will not manage sorting, filtering, or pagination.
       */
      dataMode?: 'auto';
      /**
       * The total amount of data. Required for `manual` and `sort-filter-only` mode. In `auto` mode
       * this is not required and if provided will be ignored.
       */
      totalCount?: never;
    }
  | {
      /**
       * Describes how your data is managed.
       *
       * If you have all the data client side, you probably want:
       * - `auto` - The DataView will manage sorting, filtering, and pagination.
       * - `sort-filter-only` - The DataView will manage sorting and filtering, but not pagination.
       *
       * If you are fetching data from an API, you probably want:
       * - `manual` - The DataView will not manage sorting, filtering, or pagination.
       */
      dataMode: 'manual' | 'sort-filter-only';
      /**
       * The total amount of data. Required for `manual` and `sort-filter-only` mode. In `auto` mode
       * this is not required and if provided will be ignored.
       */
      totalCount: number | undefined;
    };

/**
 * The mode in which the DataView is operating to manage data.
 * `auto` - The DataView will manage sorting, filtering, and pagination.
 * `manual` - The DataView will not manage sorting, filtering, or pagination.
 * `sort-filter-only` - The DataView will manage sorting and filtering, but not pagination.
 */
export type DataMode = NonNullable<WithDataViewDataMode['dataMode']>;

/**
 * Extends the ColumnMeta interface from react-table to include the filter definition
 * https://tanstack.com/table/latest/docs/api/core/column-def#meta
 */
declare module '@tanstack/react-table' {
  interface ColumnMeta<TData extends RowData, TValue> {
    /**
     * For internal use. Indicates if the column is a prebuilt column.
     */
    _isPrebuiltColumn?: boolean;
    /**
     * For internal use. Indicates if the initial column definition provides a size. We need this because
     * Tanstack Table will set a default size of 150px if no size is provided. If a size is not provided
     * we want to auto size the column - not use the default 150px size.
     */
    _isSizeInitialized?: boolean;
    /**
     * This controls the column cell alignment for both the header and the cell.
     *
     * To control the header separately, use `headerAlignment`.
     */
    alignment?: 'left' | 'center' | 'right';
    /**
     * This controls the header cell alignment.
     * @defaultValue "left"
     */
    headerAlignment?: 'left' | 'center' | 'right';
    /**
     * The filter definition for the column. If provided column filtering will be enabled for the column.
     */
    filter?: DataViewColumnFilterDef<TData>;
    /**
     * By default table cells will render an OS tooltip of its children. Use this to disable the tooltips,
     * or customize the tooltip that gets generated.
     * @deprecated Replace with `title`
     */
    tooltip?: false | ((cell: Cell<TData, TValue>) => string | undefined);
    /**
     * By default table cells will render an OS tooltip of its children. Use this to disable the tooltips,
     * or customize the tooltip that gets generated.
     */
    title?: false | ((cell: Cell<TData, TValue>) => string | undefined);
  }
  interface FilterFns extends DataViewFilterFns {}
}
