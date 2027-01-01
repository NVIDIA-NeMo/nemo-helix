// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import type { CellContext } from '@tanstack/react-table';

import { Dropdown, type DropdownProps } from '@nvidia/foundations-react-core';
import { MoreVert } from '@nemo/icons/icons';

import { useInnerDataViewContext } from '../../state/context';

export interface RowActionsCellProps<TData> extends Omit<DropdownProps, 'items'> {
  /**
   * The cell context from tanstack/react-table.
   */
  ctx: CellContext<TData, unknown>;
  /**
   * A function that returns the items to render in the dropdown.
   * For full details on the structure of the items, see the Dropdown component.
   *
   * For conditional row actions, return a falsey value to render nothing.
   *
   * @see [Dropdown Items Documentation](/components/dropdown#items) on the Kaizen UI docs site
   */
  rowActions?: (
    row: TData,
    ctx: CellContext<TData, unknown>
  ) => DropdownProps['items'] | false | null | undefined;
}

/**
 * @remarks
 * A cell component for the row actions column. This component is used to render the row actions
 * dropdown.
 *
 * @see {@link RowActionsCellProps}
 *
 * To customize the trigger you can pass a custom `children` prop.
 */
export function RowActionsCell<TData>({
  children,
  ctx,
  rowActions,
  ...props
}: RowActionsCellProps<TData>) {
  const { isDataViewLoadingState, isDataViewEmptyState, isDataViewErrorState } =
    useInnerDataViewContext();
  const items = rowActions?.(ctx.row.original, ctx);
  return items ? (
    <Dropdown
      aria-label="Row Actions"
      className="-mx-[var(--table-cell-inline-padding)] -my-[var(--table-cell-block-padding)]"
      disabled={isDataViewLoadingState || isDataViewEmptyState || isDataViewErrorState}
      items={items}
      showChevron={false}
      side="left"
      {...props}
    >
      {children ?? <MoreVert variant="fill" />}
    </Dropdown>
  ) : null;
}
