// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import type React from 'react';
import { useEffect, useState } from 'react';

import {
  DropdownContent,
  DropdownRoot,
  DropdownSub,
  DropdownSubContent,
  DropdownSubTrigger,
  DropdownTrigger,
  type DropdownTriggerProps,
} from '@nvidia/foundations-react-core';
import { Filter } from '@nemo/icons/icons';

import { useInnerDataViewContext } from '../../state/context';
import { ColumnFilter } from '../ColumnFilter';

/**
 * @remarks
 * FilterMenu component is used to display the filter menu in the data view. On
 * click of the filter icon, a menu will be displayed with the list of columns
 * and their respective filter input fields.
 *
 * Should be rendered inside a DataView.Toolbar component.
 *
 * @example
 * ```tsx
 * import * as DataView from "@kui-contrib/data-view";
 * ...
 * <DataView.Root>
 *   <DataView.Toolbar>
 *     <DataView.FilterMenu />
 *   </DataView.Toolbar>
 *   <DataView.TableContent />
 * </DataView.Root>
 * ```
 */
export function FilterMenu({
  children,
  closeOnFilterChange = false,
  disabled = false,
  size,
  ...props
}: {
  /**
   * The children to render in the dropdown trigger. Provide to override the default trigger.
   */
  children?: React.JSX.Element;
  /**
   * @remarks
   * Controls whether the menu should be closed when a filter is applied
   * @defaultValue false
   */
  closeOnFilterChange?: boolean;
  size?: 'small' | 'medium' | 'large';
} & Omit<DropdownTriggerProps, 'children'>) {
  const [menuKey, rerender] = useState(0);
  const { table, state } = useInnerDataViewContext();

  const filterableColumns = table.getAllLeafColumns().filter((col) => col.getCanFilter());

  useEffect(() => {
    // close Menu on column filter change
    if (closeOnFilterChange) {
      rerender((prev) => prev + 1);
    }
  }, [state.columnFiltering.state, closeOnFilterChange]);

  return (
    <DropdownRoot open={disabled ? false : undefined} key={menuKey} size={size} tabBehavior="close">
      <DropdownTrigger aria-label="Filter data" disabled={disabled} {...props}>
        {children ?? (
          <>
            <Filter />
            <span className="hide-mobile">Filter</span>
          </>
        )}
      </DropdownTrigger>
      <DropdownContent>
        {filterableColumns.map((column) => (
          <DropdownSub key={`option-${column.id}`}>
            <DropdownSubTrigger>
              {column.columnDef.meta?.filter?.label ?? (column.columnDef.header as React.ReactNode)}
            </DropdownSubTrigger>
            <DropdownSubContent filterable={column.columnDef.meta?.filter?.type === 'text'}>
              <ColumnFilter column={column} onClose={() => rerender((prev) => prev + 1)} />
            </DropdownSubContent>
          </DropdownSub>
        ))}
      </DropdownContent>
    </DropdownRoot>
  );
}
