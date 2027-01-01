// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import clsx from 'clsx';

import { TableToolbar, type TableToolbarProps } from '@nvidia/foundations-react-core';

import { useInnerDataViewContext } from '../state/context';

/**
 * @remarks
 * A component to render the main toolbar in the DataView. This contains the search bar, view toggle, and refresh button.
 * This contains persistent content that is always rendered in the toolbar.
 *
 * @example
 * ```tsx
 * import * as DataView from "@kui-contrib/data-view";
 * ...
 * <DataView.Root>
 *   <DataView.Toolbar slotBulkActions={<DataView.BulkActions />}>
 *     <DataView.SearchBar />
 *     <DataView.ViewToggleButton />
 *     <DataView.RefreshButton />
 *   </DataView.Toolbar>
 *   <DataView.AppliedFilters />
 *   <DataView.TableContent />
 * </DataView.Root>
 * ```
 */
export function Toolbar({ className, children, slotBulkActions, ...props }: TableToolbarProps) {
  const { table } = useInnerDataViewContext();
  const hasSelectedRows = table.getSelectedRowModel().flatRows.length > 0;
  return (
    <TableToolbar
      aria-label="Data view toolbar"
      className={clsx(
        '@container relative [&_.hide-mobile]:@max-md:hidden [&_.only-mobile]:@md:hidden',
        className
      )}
      slotBulkActions={slotBulkActions}
      showBulkActionsToolbar={hasSelectedRows && Boolean(slotBulkActions)}
      {...props}
    >
      {children}
    </TableToolbar>
  );
}
