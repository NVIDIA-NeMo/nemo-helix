// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { useCallback } from 'react';

import { MagnifyingGlass } from '@nemo/icons/icons';

import { DebouncedTextInput, type DebouncedTextInputProps } from './DebouncedTextInput';
import { useInnerDataViewContext } from '../state/context';

export interface DataViewSearchBarProps extends Omit<
  Partial<DebouncedTextInputProps>,
  'placeholder'
> {
  /**
   * Provide a placeholder that informs the user what they're able to search for.
   *
   * @defaultValue "Search table"
   *
   * @example "Search emails"
   */
  placeholder?: string;
}

const MagnifyingGlassIcon = <MagnifyingGlass variant="line" />;

/**
 * @remarks
 * A search bar for the data view. Should be rendered in DataView.Toolbar.
 *
 * This search bar control the DataView's "global filter" i.e. cross-column search. If your DataView
 * is configured to use client side filtering, this search bar will filter any column that does not
 * have filtering disabled.
 *
 * If your DataView can only search across a subset of columns you should set a `placeholder` that
 * informs the user what they're able to search for.
 *
 * @example
 * ```tsx
 * import * as DataView from "@kui-contrib/data-view";
 * ...
 * <DataView.Root makeColumns={({ accessor }) => [
 *   accessor("name", {
 *     header: "Name",
 *     cell: ({ row }) => <div>{row.original.name}</div>,
 *   }),
 *   accessor("email", {
 *     header: "Email",
 *     cell: ({ row }) => <div>{row.original.email}</div>,
 *   }),
 *   accessor("phone", {
 *     header: "Phone",
 *     enableFiltering: false, // disable filtering for this column
 *     cell: ({ row }) => <div>{row.original.phone}</div>,
 *   }),
 * ]}>
 *   <DataView.Toolbar>
 *     <DataView.SearchBar placeholder="Search by name or email" />
 *   </DataView.Toolbar>
 *   <DataView.TableContent />
 *   <DataView.Pagination />
 * </DataView.Root>
 * ```
 */
export function SearchBar(props: DataViewSearchBarProps) {
  const { state } = useInnerDataViewContext();
  const setSearchBar = state.searchBar.set;
  const resetPaginationToFirstPage = state.pagination.goToFirstPage;
  const handleChange = useCallback(
    (value: string) => {
      setSearchBar(value);
      resetPaginationToFirstPage();
    },
    [setSearchBar, resetPaginationToFirstPage]
  );
  return (
    <DebouncedTextInput
      dismissible
      onValueChange={handleChange}
      placeholder="Search table"
      slotStart={MagnifyingGlassIcon}
      // we use controlled state here so we can clear the input from other parts of the data view
      value={state.searchBar.state}
      {...props}
    />
  );
}
