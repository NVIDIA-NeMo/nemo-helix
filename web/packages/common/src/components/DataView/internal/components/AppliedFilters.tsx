// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import type { ReactNode } from 'react';

import type { Column } from '@tanstack/react-table';

import {
  Button,
  DropdownContent,
  DropdownRoot,
  DropdownTrigger,
  Flex,
  type FlexProps,
  Group,
  Tag,
} from '@nvidia/foundations-react-core';
import { Close } from '@nemo/icons/icons';

import { ColumnFilter } from './ColumnFilter';
import { useInnerDataViewContext } from '../state/context';
import type { FilterValue, IntentionalAny } from '../types';

function truncateString(str: string, maxLength = 20) {
  return str.length > maxLength ? `${str.slice(0, maxLength)}...` : str;
}

/**
 * @remarks
 * AppliedFilters component is used to display the list of applied filters in the DataView. This should
 * be rendered below the toolbar.
 *
 * @example
 * ```tsx
 * import * as DataView from "@kui-contrib/data-view";
 * ...
 * <DataView.Root>
 *   <DataView.Toolbar>
 *     <DataView.FilterMenu />
 *     ...
 *   </DataView.Toolbar>
 *   <DataView.AppliedFilters />
 *   <DataView.TableContent />
 * </DataView.Root>
 * ```
 */
export function AppliedFilters(props: Partial<FlexProps>) {
  const { table } = useInnerDataViewContext();
  const filteredValues = table.getState().columnFilters;

  if (filteredValues.length === 0) {
    return null;
  }

  return (
    <Flex align="center" gap="density-xs" wrap="wrap" {...props}>
      {filteredValues.map(({ id: columnId, value }) => (
        <ColumnFilterTag
          column={table.getColumn(columnId)}
          key={columnId}
          value={value as FilterValue}
        />
      ))}
      <Button
        className="text-nowrap"
        data-testid="clear-filters"
        onClick={() => table.setColumnFilters([])}
        size="small"
        kind="tertiary"
      >
        <Close variant="fill" />
        <span className="hide-mobile">Clear Filters</span>
      </Button>
    </Flex>
  );
}

function formatValue(
  value: string | Record<string, IntentionalAny> | string[],
  optionsValuesOverrides?: Record<string, string>
): string {
  if (typeof value === 'string') {
    return optionsValuesOverrides?.[value] ?? value;
  }
  if (Array.isArray(value)) {
    return value.map((val) => optionsValuesOverrides?.[val] ?? val).join(', ');
  }
  if (typeof value === 'object') {
    return Object.keys(value)
      .map((val) => optionsValuesOverrides?.[val] ?? val)
      .join(', ');
  }
  return JSON.stringify(value);
}

/**
 * @remarks A tag that represents a filter applied to a table.
 */
export function ColumnFilterTag({
  column,
  value,
}: {
  column: Column<IntentionalAny> | undefined;
  value: FilterValue | string[];
}) {
  if (!(column && column.columnDef.meta?.filter)) {
    return null;
  }
  const filterDef = column.columnDef.meta?.filter;
  const columnLabel = filterDef.label ?? (column.columnDef.header as ReactNode);
  const optionsValuesOverrides =
    (filterDef.type === 'single-select' || filterDef.type === 'multi-select') &&
    filterDef.options?.reduce(
      (acc, curr) => {
        acc[curr.value] = curr.label ?? curr.value;
        return acc;
      },
      {} as Record<string, string>
    );
  const truncatedValue = value
    ? truncateString(formatValue(value, optionsValuesOverrides || undefined))
    : '';

  return (
    <DropdownRoot tabBehavior="close">
      <Group>
        <DropdownTrigger asChild>
          <Tag className="whitespace-nowrap" color="gray" density="compact" kind="outline">
            <b>{columnLabel}: </b>
            {truncatedValue}
          </Tag>
        </DropdownTrigger>
        <DropdownContent filterable={filterDef.type === 'text'}>
          <ColumnFilter column={column} id="applied-filter" />
        </DropdownContent>
        <Tag
          aria-label="Clear filter"
          color="gray"
          density="compact"
          kind="outline"
          onClick={() => {
            column.setFilterValue(undefined);
          }}
        >
          <Close variant="fill" />
        </Tag>
      </Group>
    </DropdownRoot>
  );
}
