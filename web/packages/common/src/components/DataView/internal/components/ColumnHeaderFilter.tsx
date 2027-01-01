// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { useRef, useState } from 'react';

import type { Column } from '@tanstack/react-table';
import clsx from 'clsx';

import {
  Button,
  DropdownContent,
  DropdownRoot,
  DropdownTrigger,
  type DropdownTriggerProps,
  StatusIndicator,
} from '@nvidia/foundations-react-core';
import { Filter } from '@nemo/icons/icons';

import { ColumnFilter } from './ColumnFilter';
import type { IntentionalAny } from '../types';

/**
 * @remarks
 * Renders a single column's filter as a control in its table column header, so a column can be
 * filtered without opening the toolbar `FilterMenu`. The column opts in by declaring `meta.filter` —
 * the same definition `FilterMenu` reads — so both surfaces render the same controls and write to the
 * same `columnFiltering` state. Applying a filter here updates the `FilterMenu` and `AppliedFilters`
 * chips, and vice versa.
 *
 * `TableContent` and `VirtualizedTableContent` render this for you when passed
 * `showColumnHeaderFilters`. Render it directly only when building a custom column header.
 *
 * The control is announced as `Filter by <column>`, with `active` appended while filtered. Its name
 * comes from `meta.filter.label` when set and the column's `header` when it is a string. Give columns
 * whose `header` renders JSX a `label` — otherwise the control falls back to announcing the column
 * id.
 */
export function ColumnHeaderFilter({
  className,
  column,
  size = 'small',
  ...props
}: {
  /**
   * The column to filter. Must declare `meta.filter`; nothing renders if it doesn't.
   */
  column: Column<IntentionalAny>;
  size?: 'small' | 'medium' | 'large';
} & Omit<DropdownTriggerProps, 'children' | 'size'>) {
  const [open, setOpen] = useState(false);
  const triggerRef = useRef<HTMLButtonElement>(null);
  const filter = column.columnDef.meta?.filter;
  const handleOpenChange = (nextOpen: boolean) => {
    setOpen(nextOpen);
    if (!nextOpen) {
      // Wait until the closing key event finishes so its keyup cannot reactivate the trigger.
      setTimeout(() => triggerRef.current?.focus());
    }
  };

  if (!filter) {
    return null;
  }

  const isFiltered = column.getIsFiltered();
  const columnLabel =
    filter.label ??
    (typeof column.columnDef.header === 'string' ? column.columnDef.header : column.id);

  return (
    <DropdownRoot onOpenChange={handleOpenChange} open={open} size={size} tabBehavior="close">
      <DropdownTrigger
        asChild
        aria-label={`Filter by ${columnLabel}${isFiltered ? ', active' : ''}`}
        // `shrink-0` keeps the trigger intact when the header cell is a flex container, which is
        // how `VirtualizedTableContent` lays out its headers
        className={clsx(className, 'data-view-header-filter relative shrink-0 align-middle')}
        ref={triggerRef}
        showChevron={false}
        {...props}
      >
        <Button data-state={isFiltered ? 'open' : undefined} kind="tertiary" size="tiny">
          {isFiltered && (
            <StatusIndicator
              aria-hidden="true"
              className="absolute top-0 right-0"
              color="blue"
              size="small"
            />
          )}
          <Filter variant="line" />
        </Button>
      </DropdownTrigger>
      <DropdownContent align="end" filterable={filter.type === 'text'}>
        <ColumnFilter column={column} id="header-filter" onClose={() => handleOpenChange(false)} />
      </DropdownContent>
    </DropdownRoot>
  );
}
