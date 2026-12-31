// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import type React from 'react';

import type { Row, Table } from '@tanstack/react-table';

import { Button, Divider, Flex, Text } from '@nvidia/foundations-react-core';
import { Close } from '@nemo/icons/icons';

import { useInnerDataViewContext } from '../state/context';

export interface DataViewBulkActionsProps<TData> {
  /**
   * A function that returns a React node to render. This function is called with the selected rows
   * and the table. Use this to render buttons for your bulk actions.
   *
   * @example
   * ```tsx
   * <DataView.BulkActions>
   *   {({ selectedRows, table }) => (...render your buttons here...)}
   * </DataView.BulkActions>
   * ```
   */
  children: (props: { selectedRows: Row<TData>[]; table: Table<TData> }) => React.JSX.Element;
  onCancel?: () => void;
}

/**
 * @remarks
 * A component to render bulk actions. This component must be rendered in the `DataView.Toolbar` component
 * so it can position itself over the `DataView.Toolbar` correctly.
 *
 * @see {@link DataViewBulkActionsProps}
 *
 * @example
 * ```tsx
 * import * as DataView from "@kui-contrib/data-view";
 * ...
 * <DataView.Toolbar>
 *   <DataView.BulkActions>
 *     {({ selectedRows, table }) => (
 *       <>
 *         <Button kind="tertiary" onClick={() => edit(selectedRows)}>Edit</Button>
 *         <Button color="danger" kind="tertiary" onClick={() => delete(selectedRows)}>Delete</Button>
 *       </>
 *     )}
 *   </DataView.BulkActions>
 * </DataView.Toolbar>
 * ```
 */
export function BulkActions<TData>({ children, onCancel }: DataViewBulkActionsProps<TData>) {
  const { table } = useInnerDataViewContext();
  const selectedRows = table.getSelectedRowModel().flatRows;
  return (
    <>
      <Text kind="label/regular/md">
        {selectedRows.length} {selectedRows.length === 1 ? 'row' : 'rows'} selected
      </Text>
      <Flex align="center" gap="density-xs">
        {children({ selectedRows, table })}
        <Divider orientation="vertical" />
        <Button
          kind="tertiary"
          onClick={() => {
            table.resetRowSelection();
            onCancel?.();
          }}
        >
          <span className="only-mobile">
            <Close variant="line" />
          </span>
          <span className="hide-mobile">Cancel</span>
        </Button>
      </Flex>
    </>
  );
}
