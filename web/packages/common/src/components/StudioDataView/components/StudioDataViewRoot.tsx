// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import {
  type DataViewProps,
  type FilterItem,
  type IntentionalAny,
  type MakeColumns,
  type PrebuiltColumns,
  Root as KuiRoot,
  type RowActionsCellProps,
} from '@nemo/common/src/components/DataView';
import {
  isNumberRangeFilter,
  numberRangeFilterFn,
} from '@nemo/common/src/components/StudioDataView/utils/numberRangeFilter';
import type { FlexProps } from '@nvidia/foundations-react-core';
import type { Column, ColumnDef } from '@tanstack/react-table';
import { useCallback, useMemo, type JSX } from 'react';

const hideMenusWithoutActions = <TData,>(
  rowActions: RowActionsCellProps<TData>['rowActions']
): RowActionsCellProps<TData>['rowActions'] => {
  if (!rowActions) {
    return undefined;
  }
  return (row, ctx) => {
    const items = rowActions(row, ctx);
    const hasAction =
      items && items.some((item) => typeof item === 'string' || item.kind !== 'divider');
    return hasAction ? items : null;
  };
};

const withStudioPrebuiltColumns = (prebuiltColumns: PrebuiltColumns): PrebuiltColumns => ({
  ...prebuiltColumns,
  rowActionsColumn: (options) =>
    prebuiltColumns.rowActionsColumn({
      ...options,
      rowActions: hideMenusWithoutActions(options?.rowActions),
    }),
});

const withNumberRangeFilterFn = <TData,>(
  column: ColumnDef<TData, IntentionalAny>
): ColumnDef<TData, IntentionalAny> =>
  isNumberRangeFilter(column.meta?.filter) && !column.filterFn
    ? { ...column, filterFn: numberRangeFilterFn }
    : column;

const MAX_FILTER_OPTIONS = 500;

const buildFilterOptions = (column: Column<IntentionalAny>): FilterItem[] =>
  Array.from(column.getFacetedUniqueValues().keys())
    .filter((value) => value !== null && value !== undefined)
    .sort()
    .slice(0, MAX_FILTER_OPTIONS)
    .map((value) => ({ value: String(value) }));

const withFilterOptions = <TData,>(
  column: ColumnDef<TData, IntentionalAny>
): ColumnDef<TData, IntentionalAny> => {
  const filter = column.meta?.filter;
  if (filter?.type !== 'single-select' && filter?.type !== 'multi-select') {
    return column;
  }
  if (filter.options || filter.optionsBuilder) {
    return column;
  }
  return {
    ...column,
    meta: { ...column.meta, filter: { ...filter, optionsBuilder: buildFilterOptions } },
  };
};

const withLockedColumnFilter = <TData,>(
  column: ColumnDef<TData, IntentionalAny>
): ColumnDef<TData, IntentionalAny> =>
  column.enableColumnFilter === false && column.meta?.filter
    ? Object.defineProperty({ ...column }, 'enableColumnFilter', {
        enumerable: true,
        get: () => false,
        set: () => undefined,
      })
    : column;

const toStudioColumn = <TData,>(
  column: ColumnDef<TData, IntentionalAny>
): ColumnDef<TData, IntentionalAny> =>
  withLockedColumnFilter(withFilterOptions(withNumberRangeFilterFn(column)));

/**
 * The root component for the DataView. All DataView components should be rendered within this
 * component, which provides the context.
 */
export function StudioDataViewRoot<TData>({
  makeColumns,
  requestStatus,
  state,
  ...props
}: DataViewProps<TData> & FlexProps): JSX.Element {
  const makeStudioColumns = useCallback<MakeColumns<TData>>(
    (columnHelper, prebuiltColumns) =>
      makeColumns(columnHelper, withStudioPrebuiltColumns(prebuiltColumns)).map(toStudioColumn),
    [makeColumns]
  );
  const columnVisibility = state.columnVisibility.state;
  const freshColumnVisibility = useMemo(
    () => ({ ...columnVisibility }),
    // eslint-disable-next-line react-hooks/exhaustive-deps -- makeColumns and requestStatus force a new object
    [columnVisibility, makeColumns, requestStatus]
  );
  return (
    <KuiRoot
      {...props}
      makeColumns={makeStudioColumns}
      requestStatus={requestStatus}
      state={{
        ...state,
        columnVisibility: { ...state.columnVisibility, state: freshColumnVisibility },
      }}
    />
  );
}
