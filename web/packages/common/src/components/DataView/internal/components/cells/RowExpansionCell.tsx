// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import type { CellContext, HeaderContext } from '@tanstack/react-table';

import { Button, type ButtonProps } from '@nvidia/foundations-react-core';
import { ChevronDoubleDown, ChevronDoubleUp, ChevronDown, ChevronUp } from '@nemo/icons/icons';

import { useInnerDataViewContext } from '../../state/context';

const isDev = process.env.NODE_ENV !== 'production';

let hasWarnedMissingExpandableRows = false;

export interface RowExpansionCellProps<TData> extends ButtonProps {
  /**
   * The cell context from tanstack/react-table.
   */
  ctx: CellContext<TData, unknown>;
}

/**
 * @remarks
 * A cell component for the row expansion column. This component is used to render the row expansion
 * button. This component will only render if the row is expandable.
 *
 * @see {@link RowExpansionCellProps}
 *
 * To customize the trigger you can pass a custom `children` prop. You can use the `data-expanded`
 * attribute to style the custom button based on the row's expansion state.
 */
export function RowExpansionCell<TData>({
  children,
  ctx,
  ...props
}: { ctx: CellContext<TData, unknown> } & ButtonProps) {
  const { isDataViewLoadingState, isDataViewEmptyState, isDataViewErrorState } =
    useInnerDataViewContext();
  const expanded = ctx.row.getIsExpanded();
  return (
    (ctx.row.getCanExpand() || isDataViewLoadingState) && (
      <Button
        aria-label={expanded ? 'Collapse row' : 'Expand row'}
        className="-mx-[var(--table-cell-inline-padding)] -my-[var(--table-cell-block-padding)]"
        data-expanded={expanded}
        disabled={isDataViewLoadingState || isDataViewEmptyState || isDataViewErrorState}
        kind="tertiary"
        onClick={ctx.row.getToggleExpandedHandler()}
        {...props}
      >
        {children ?? (expanded ? <ChevronUp /> : <ChevronDown />)}
      </Button>
    )
  );
}

export interface RowExpansionHeaderCellProps<TData> extends ButtonProps {
  /**
   * The header context from tanstack/react-table.
   */
  ctx: HeaderContext<TData, unknown>;
}

/**
 * @remarks
 * A header cell component for the row expansion column. This component is used to render the row
 * expansion button. This component will only render if the table has any expandable rows.
 *
 * @see {@link RowExpansionHeaderCellProps}
 *
 * To customize the trigger you can pass a custom `children` prop. You can use the `data-all-expanded`
 * attribute to style the custom button based on the table's expansion state.
 */
export function RowExpansionHeaderCell<TData>({
  children,
  ctx,
  ...props
}: RowExpansionHeaderCellProps<TData>) {
  const { isDataViewLoadingState, isDataViewEmptyState, isDataViewErrorState } =
    useInnerDataViewContext();
  const canSomeRowsExpand = ctx.table.getCanSomeRowsExpand();
  const isAllRowsExpanded = ctx.table.getIsAllRowsExpanded();

  if (
    isDev &&
    !hasWarnedMissingExpandableRows &&
    !canSomeRowsExpand &&
    !isDataViewLoadingState &&
    !isDataViewEmptyState &&
    !isDataViewErrorState
  ) {
    hasWarnedMissingExpandableRows = true;
    console.warn(
      '@kui-contrib/data-view: rowExpansionColumn() was used, but no rows can expand. Add subRows, provide renderCustomRowExpansion, set reactTableOptions.getRowCanExpand, or remove rowExpansionColumn().'
    );
  }

  return (
    canSomeRowsExpand && (
      <Button
        aria-label={isAllRowsExpanded ? 'Collapse all rows' : 'Expand all rows'}
        // no negative margins here (unlike the body cell): `TableColumnHeader` renders header
        // cells with `p-0` and applies the cell inline padding on the header layout instead
        data-all-expanded={isAllRowsExpanded}
        disabled={isDataViewLoadingState || isDataViewEmptyState || isDataViewErrorState}
        kind="tertiary"
        onClick={ctx.table.getToggleAllRowsExpandedHandler()}
        {...props}
      >
        {children ?? (isAllRowsExpanded ? <ChevronDoubleUp /> : <ChevronDoubleDown />)}
      </Button>
    )
  );
}
