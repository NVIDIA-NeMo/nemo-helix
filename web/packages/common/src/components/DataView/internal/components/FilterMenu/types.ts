// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import type React from 'react';

import type { Column } from '@tanstack/react-table';

/**
 * @remarks
 * When managing the state for a multi-select type filter we need to track multiple values - we do
 * so with a Record where the key is the value of the filter item and the value is a boolean indicating
 * whether the filter item is selected(always true in this case).
 */
export type MultiState = Record<FilterItem['value'], true>;

/**
 * @remarks
 * When managing the state for a filter it can be a string(the value of a text filter or single-select),
 * or a MultiState for multi-select filters. If a value hasn't been applied it can be `undefined`.
 */
export type FilterValue = string | MultiState | undefined;

/**
 * @remarks
 * When defining single or multi select filters provide your options in this format. If a label is not
 * provided, the `value` will be used as the label.
 */

export interface FilterItem {
  /**
   * Whether the filter item is disabled
   * @defaultValue false
   */
  disabled?: boolean;
  /**
   * The label to display for the filter item. If not provided, the id will be used as the label.
   */
  label?: string;
  /**
   * The value to use when filtering
   */
  value: string;
}

export type DataViewColumnFilterDef<TData> = {
  /**
   * The label for the applied filter, will default to the Header if not provided.
   */
  label?: string;
  /**
   * Whether the filter is loading. If `true` the filter will be put into a loading state.
   * @defaultValue false
   */
  loading?: boolean;
  /**
   * Whether this column's filter is reachable from a control in its table column header, in addition
   * to the `FilterMenu`. Overrides the `showColumnHeaderFilters` prop on `TableContent` for this
   * column, so a single column can opt in — or out — independently of the rest of the table.
   *
   * @defaultValue the `showColumnHeaderFilters` prop on `TableContent`
   */
  showInHeader?: boolean;
} & (
  | {
      /**
       * Use this option to render a text filter.
       */
      type: 'text';
      /**
       * The placeholder to display in the text filter.
       * @defaultValue "Filter"
       */
      placeholder?: string;
    }
  | {
      /**
       * Use this option to render a boolean filter.
       */
      type: 'boolean';
    }
  | {
      /**
       * Use this option when selecting a single or multiple options from a list. `single-select`
       * will render radio buttons, `multi-select` will render checkboxes.
       */
      type: 'single-select' | 'multi-select';
      /**
       * The options to display in the filter. If label is not provided, the id will be used as the label.
       * If options is `undefined` then the table will use the default `optionsBuilder` to generate options
       * from the first 500 unique values from currently filtered data.
       */
      options?: FilterItem[];
      /**
       * If you want to customize the options that are displayed in the filter, you can provide a function
       * that will be called with the column and should return an array of FilterItem.
       *
       * By default the table will use the first 500 unique values from currently filtered data.
       */
      optionsBuilder?: (column: Column<TData>) => FilterItem[];
    }
  | {
      /**
       * This option means you are providing a custom filter component to render.
       */
      type: 'custom';
      /**
       * Render function to build a custom filter. To ensure your custom filter component is accessible,
       * keyboard navigable and follows the KUI11 design system, please ensure it's built using KUI11
       * MenuItem components.
       *
       * @param props - props to pass to the custom filter component
       * @returns A React node representing the custom filter
       * @example
       * ```tsx
       * renderFilter: ({ setValue, value }) => {
       * 	return (
       * 		<MenuItemCheckBox
       * 			checked={value}
       * 			onChange={() => setValue(!value)}
       * 			size="small"
       * 		>
       * 			Custom Filter
       * 		</MenuItemCheckBox>
       * 	);
       * }
       * ```
       */
      renderFilter: (props: {
        column: Column<TData>;
        setValue: React.Dispatch<React.SetStateAction<FilterValue>>;
        value: FilterValue;
      }) => React.JSX.Element;
    }
);
