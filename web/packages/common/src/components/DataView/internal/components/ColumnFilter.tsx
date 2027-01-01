// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import type { Column } from '@tanstack/react-table';

import {
  Button,
  DropdownCheckboxItem,
  DropdownItem,
  DropdownRadioGroup,
  DropdownRadioGroupItem,
  Spinner,
} from '@nvidia/foundations-react-core';

import { DebouncedTextInput } from './DebouncedTextInput';
import { useFilterState } from './FilterMenu/hooks/useFilterState';
import type { MultiState } from './FilterMenu/types';

export function ColumnFilter<TData>({
  column,
  onClose,
  id,
}: {
  column: Column<TData>;
  onClose?: () => void;
  /** Optional: additional ID to prefix to form names */
  id?: string;
}) {
  const { onChange, onMultiValueChange, value } = useFilterState(column.getFilterValue());

  const filter = column.columnDef.meta?.filter;
  if (!filter) {
    // At this point column is guaranteed to have a filter property
    return null;
  }

  if (filter.loading) {
    return (
      <div className="p-3">
        <Spinner slotDescription="Loading filters..." size="small" />
      </div>
    );
  }

  let filterComponent;

  if (filter.type === 'text') {
    filterComponent = (
      <div className="nv-density-compact w-full p-2">
        <DebouncedTextInput
          attributes={{
            Input: {
              onKeyDown: (e) => {
                if (e.key === 'Enter' && !e.nativeEvent.isComposing) {
                  column.setFilterValue(e.currentTarget.value || undefined);
                  onClose?.();
                }
              },
            },
          }}
          onValueChange={onChange}
          placeholder={filter.placeholder || 'Filter'}
          size="small"
          value={(value as string | undefined) ?? ''}
        />
      </div>
    );
  } else if (filter.type === 'boolean') {
    const filterValue = value as Record<string, boolean> | undefined;
    filterComponent = ['True', 'False', 'Blank'].map((value) => (
      <DropdownCheckboxItem
        key={value}
        checked={filterValue?.[value] ?? false}
        onCheckedChange={() => {
          onMultiValueChange(value);
        }}
      >
        {value}
      </DropdownCheckboxItem>
    ));
  } else if (filter.type === 'custom') {
    filterComponent = filter.renderFilter({
      column,
      setValue: onChange,
      value,
    });
  } else if (filter.type === 'single-select') {
    const filterOptions = filter.options ?? filter.optionsBuilder?.(column);
    if (filterOptions) {
      filterComponent = (
        <div className="size-full overflow-y-auto">
          <DropdownRadioGroup
            name={id ? `${id}-${column.id}` : column.id}
            onValueChange={onChange}
            value={value as string}
          >
            {filterOptions.map((item) => (
              <DropdownRadioGroupItem disabled={item.disabled} key={item.value} value={item.value}>
                {item.label ?? item.value.toString()}
              </DropdownRadioGroupItem>
            ))}
          </DropdownRadioGroup>
        </div>
      );
    } else {
      console.error(
        `DataView: Auto-generating options for column ${column.id} failed. Please provide options for the filter.`
      );
    }
  } else if (filter.type === 'multi-select') {
    const filterOptions = filter.options ?? filter.optionsBuilder?.(column);
    if (filterOptions) {
      const enabledFilterOptions = filterOptions.filter((item) => !item.disabled);
      const selectedValues = (value as MultiState | undefined) ?? {};
      const allSelected =
        enabledFilterOptions.length > 0 &&
        enabledFilterOptions.every((item) => selectedValues[item.value]);
      const someSelected = enabledFilterOptions.some((item) => selectedValues[item.value]);

      filterComponent = (
        <div className="size-full overflow-y-auto">
          <DropdownCheckboxItem
            checked={allSelected ? true : someSelected ? 'indeterminate' : false}
            onCheckedChange={() => {
              onChange(
                allSelected
                  ? {}
                  : Object.fromEntries(enabledFilterOptions.map((item) => [item.value, true]))
              );
            }}
          >
            Select all
          </DropdownCheckboxItem>
          {filterOptions.map((item) => (
            <DropdownCheckboxItem
              checked={selectedValues[item.value] ?? false}
              disabled={item.disabled}
              key={item.value}
              onCheckedChange={() => onMultiValueChange(item.value)}
            >
              {item.label ?? item.value}
            </DropdownCheckboxItem>
          ))}
        </div>
      );
    } else {
      console.error(
        `DataView: Auto-generating options for column ${column.id} failed. Please provide options for the filter.`
      );
    }
  }

  const isEmpty = !value || (typeof value === 'object' && Object.keys(value).length === 0);

  return (
    <>
      {filterComponent}
      <DropdownItem
        className="nv-density-compact"
        onSelect={() => {
          column.setFilterValue(isEmpty ? undefined : value);
        }}
        // do not allow typeahead to select apply filter button
        filterValue=""
      >
        <Button asChild className="!w-full text-nowrap" size="small" kind="secondary">
          <span>Apply Filter</span>
        </Button>
      </DropdownItem>
    </>
  );
}
