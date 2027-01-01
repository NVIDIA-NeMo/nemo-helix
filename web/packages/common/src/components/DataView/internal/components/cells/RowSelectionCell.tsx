// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import type { CellContext, HeaderContext } from '@tanstack/react-table';

import { Checkbox, type CheckboxProps } from '@nvidia/foundations-react-core';

import { useInnerDataViewContext } from '../../state/context';
import { handleRowSelectionChange } from '../../utils/rowSelectionUtils';

/**
 * @remarks
 * A cell component for the row selection column. This component is used to render the row selection
 * checkbox. This component will only render disabled if the row is not selectable.
 */
export function RowSelectionCell<TData>({
  ctx,
  ...props
}: {
  /**
   * The cell context from tanstack/react-table.
   */
  ctx: CellContext<TData, unknown>;
} & CheckboxProps) {
  const { isDataViewLoadingState, isDataViewEmptyState, isDataViewErrorState } =
    useInnerDataViewContext();
  const canSelect = ctx.row.getCanSelect();
  const isSelected = ctx.row.getIsSelected();
  const getIsSomeRowsSelected = ctx.row.getIsSomeSelected();
  return (
    <Checkbox
      aria-label={isSelected ? 'Deselect row' : 'Select row'}
      checked={getIsSomeRowsSelected ? 'indeterminate' : isSelected}
      data-selected={isSelected}
      data-has-selected-rows={getIsSomeRowsSelected}
      disabled={
        isDataViewLoadingState || isDataViewEmptyState || isDataViewErrorState || !canSelect
      }
      onChange={(event) => handleRowSelectionChange(ctx.table, ctx.row, event)}
      {...props}
    />
  );
}

/**
 * @remarks
 * A header cell component for the row selection column. This component is used to render the global
 * selection checkbox.
 */
export function RowSelectionHeaderCell<TData>({
  ctx,
  ...props
}: {
  /**
   * The header context from tanstack/react-table.
   */
  ctx: HeaderContext<TData, unknown>;
} & CheckboxProps) {
  const { isDataViewLoadingState, isDataViewEmptyState, isDataViewErrorState } =
    useInnerDataViewContext();
  const isAllRowsSelected = ctx.table.getIsAllRowsSelected();
  const isSomeRowsSelected = ctx.table.getIsSomeRowsSelected();
  return (
    <Checkbox
      attributes={{
        CheckboxInput: {
          'aria-label': isAllRowsSelected ? 'Deselect all rows' : 'Select all rows',
        },
      }}
      checked={isAllRowsSelected || (isSomeRowsSelected && 'indeterminate')}
      disabled={isDataViewLoadingState || isDataViewEmptyState || isDataViewErrorState}
      onCheckedChange={(c) => {
        ctx.table.toggleAllRowsSelected(c === 'indeterminate' ? false : c);
      }}
      {...props}
    />
  );
}
