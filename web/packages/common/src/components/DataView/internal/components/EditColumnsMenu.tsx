// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import type React from 'react';

import { flexRender } from '@tanstack/react-table';

import {
  DropdownContent,
  DropdownRoot,
  type DropdownRootProps,
  DropdownTrigger,
  type DropdownTriggerProps,
  MenuCheckboxItem,
  MenuSection,
} from '@nvidia/foundations-react-core';
import { childrenToText } from '@nvidia/foundations-react-core/lib';
import { Sliders } from '@nemo/icons/icons';

import { useInnerDataViewContext } from '../state/context';

interface EditColumnsMenuProps
  extends Pick<DropdownRootProps, 'size'>, Omit<DropdownTriggerProps, 'children' | 'size'> {
  /**
   * The content to render inside the dropdown trigger. This will be rendered before the columns.
   */
  children?: React.JSX.Element;
  /**
   * Additional content to render inside the menu. These should be menu items and will be rendered
   * after the columns.
   * @example
   * ```tsx
   * <DataView.EditColumnsMenu slotContent={<>
   *   <Divider />
   *   <MenuSection slotHeading="Table Density">
   *     <DropdownItem onSelect={() => setTableDensity("compact")}>Compact</DropdownItem>
   *     <DropdownItem onSelect={() => setTableDensity("default")}>Default</DropdownItem>
   *     <DropdownItem onSelect={() => setTableDensity("spacious")}>Spacious</DropdownItem>
   *   </MenuSection>
   *   <Divider />
   *   <MenuSection slotHeading="Table Mode">
   *     <DropdownItem onSelect={() => setTableMode("table")} slotStart={<LayoutRows />}>Table</DropdownItem>
   *     <DropdownItem onSelect={() => setTableMode("card")} slotStart={<LayoutCards />}>Card</DropdownItem>
   *     <DropdownItem onSelect={() => setTableMode("graph")} slotStart={<LayoutGraph />}>Graph</DropdownItem>
   *   </MenuSection>
   * </>} />
   * ```
   */
  slotContent?: React.JSX.Element;
}
/**
 * @remarks
 * When clicked this button renders a menu to control column settings.
 *
 * @example
 * ```tsx
 * import * as DataView from "@kui-contrib/data-view";
 * ...
 * <DataView.Root>
 *   <DataView.Toolbar>
 *     <DataView.EditColumnsMenu />
 *   </DataView.Toolbar>
 *   <DataView.TableContent />
 * </DataView.Root>
 * ```
 */
export function EditColumnsMenu({ children, size, slotContent, ...props }: EditColumnsMenuProps) {
  const { table } = useInnerDataViewContext();
  // we have to use columns instead of headers because when visibility changes
  // the headers are filtered out
  const columns = table.getAllColumns();
  return (
    <DropdownRoot size={size} tabBehavior="close">
      <DropdownTrigger aria-label="Toggle column visibility" {...props}>
        {children ?? (
          <>
            <Sliders variant="fill" />
            <span className="hide-mobile">View</span>
          </>
        )}
      </DropdownTrigger>
      <DropdownContent>
        <MenuSection slotHeading="Toggle Columns">
          {columns
            .filter((col) => col.getCanHide())
            .map((column) => {
              const headerContext =
                typeof column.columnDef.header === 'string'
                  ? undefined
                  : table
                      .getFlatHeaders()
                      .find((header) => header.id === column.id)
                      ?.getContext();
              return (
                <MenuCheckboxItem
                  key={column.id}
                  checked={column.getIsVisible()}
                  filterValue={childrenToText(column.columnDef.header as React.ReactNode)}
                  onCheckedChange={(value) => {
                    column.toggleVisibility(!!value);
                  }}
                >
                  {flexRender(
                    column.columnDef.header,
                    // https://github.com/TanStack/table/blob/main/packages/react-table/src/index.tsx#L20
                    // safe to be undefined
                    headerContext!
                  )}
                </MenuCheckboxItem>
              );
            })}
        </MenuSection>
        {slotContent}
      </DropdownContent>
    </DropdownRoot>
  );
}
