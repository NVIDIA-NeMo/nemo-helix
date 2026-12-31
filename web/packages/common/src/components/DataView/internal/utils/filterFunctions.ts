// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { rankItem } from '@tanstack/match-sorter-utils';
import type { FilterFn } from '@tanstack/react-table';

import type { MultiState } from '../components/FilterMenu/types';
import type { IntentionalAny } from '../types';

/**
 * @remarks
 * Supplemental filter functions for the DataView component. These are custom filter functions we're
 * including that can be used in the `filterFn` or `globalFilterFn` props.
 */
export const filterFunctions = {
  /**
   * @remarks
   * "Fuzzy" filter - this will approximately match the text entered to the data in the column.
   *
   * @see https://tanstack.com/table/latest/docs/guide/fuzzy-filtering#defining-a-custom-fuzzy-filter-function
   */
  fuzzy: (row, columnId, value, addMeta) => {
    // Rank the item
    const itemRank = rankItem(row.getValue(columnId), value);
    // Store the itemRank info
    addMeta({ itemRank });
    // Return if the item should be filtered in/out
    return itemRank.passed;
  },
  /**
   * @deprecated - use `includesString` instead
   */
  singleSelect: (row, columnId, value: string | undefined) => {
    const rowValue = `${row.getValue(columnId)}`.toLowerCase();
    return rowValue === value?.toLowerCase();
  },
  /**
   * @remarks
   * Case insensitive multi-select filter.
   */
  multiSelect: (row, columnId, value: MultiState | undefined) => {
    const rowValue = `${row.getValue(columnId)}`;
    return Object.keys(value ?? {}).some((value) => value.toLowerCase() === rowValue.toLowerCase());
  },
  /**
   * @remarks
   * Case sensitive multi-select filter.
   */
  multiSelectSensitive: (row, columnId, value: MultiState | undefined) => {
    const rowValue = `${row.getValue(columnId)}`;
    return Object.keys(value ?? {}).some((value) => value === rowValue);
  },
} satisfies Record<string, FilterFn<IntentionalAny>>;

export type DataViewFilterFns = typeof filterFunctions;
