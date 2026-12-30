// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import {
  type DataViewProps,
  type IntentionalAny,
  type MakeColumns,
  type PrebuiltColumns,
  Root as InternalRoot,
  type RowActionsCellProps,
} from '@nemo/common/src/components/DataView/internal';
import {
  isNumberRangeFilter,
  numberRangeFilterFn,
} from '@nemo/common/src/components/StudioDataView/utils/numberRangeFilter';
import type { FlexProps } from '@nvidia/foundations-react-core';
import type { ColumnDef } from '@tanstack/react-table';
import { useCallback, type JSX } from 'react';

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

/**
 * The root component for the DataView. All DataView components should be rendered within this
 * component, which provides the context.
 */
export function Root<TData>({
  makeColumns,
  ...props
}: DataViewProps<TData> & FlexProps): JSX.Element {
  const makeStudioColumns = useCallback<MakeColumns<TData>>(
    (columnHelper, prebuiltColumns) =>
      makeColumns(columnHelper, withStudioPrebuiltColumns(prebuiltColumns)).map(
        withNumberRangeFilterFn
      ),
    [makeColumns]
  );
  return <InternalRoot {...props} makeColumns={makeStudioColumns} />;
}
