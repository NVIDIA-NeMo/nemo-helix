// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { useCallback, useMemo } from 'react';

import { type TabItem, Tabs as KuiTabs, type TabsProps } from '@nvidia/foundations-react-core';

import { useInnerDataViewContext } from '../state/context';

interface DeprecatedDataViewTab {
  children?: never;
  /**
   * An optional count value to append to the label in parenthesis
   * @example
   * ```ts
   * { label: 'All', count: 10, value: 'all' } => 'All (10)'
   * { label: 'Ready', count: undefined, value: 'ready' } => 'Ready'
   * ```
   */
  count?: number;
  /**
   * The label to display in the tab. This must be a unique string.
   * @deprecated Use `children` instead. This will be removed in the next major version.
   */
  label: string;
  /**
   * The value to return when the tab is selected.
   */
  value: string;
}

/**
 * A DataView Tab.
 */
export type DataViewTab =
  | DeprecatedDataViewTab
  | (Pick<TabItem, 'children' | 'disabled' | 'attributes' | 'value'> & {
      /**
       * An optional count value to append to the label in parenthesis
       * @example
       * ```ts
       * { children: 'All', count: 10, value: 'all' } => 'All (10)'
       * { children: 'Ready', count: undefined, value: 'ready' } => 'Ready'
       * ```
       */
      count?: number;
      /**
       * @deprecated Use `children` instead. This will be removed in the next major version.
       */
      label?: never;
    });

/**
 * @remarks
 * A component to render tabs for the DataView component. This component is used to switch between
 * different views of the data. This should be rendered directly above the table/content.
 *
 * @example
 * ```tsx
 * import * as DataView from "@kui-contrib/data-view";
 * ...
 * <DataView.Root>
 *   <DataView.Tabs tabs={[
 *     { children: 'All', value: 'all', count: allCount },
 *     { children: 'Ready', value: 'ready' },
 *     { children: 'In Progress', value: 'in-progress' },
 *     { children: 'Completed', value: 'completed' },
 *   ]} />
 *   <DataView.Toolbar>... </DataView.Toolbar>
 *   <DataView.TableContent />
 * </DataView.Root>
 * ```
 */
export function Tabs({ tabs, ...props }: { tabs: DataViewTab[] } & Partial<TabsProps>) {
  const { state } = useInnerDataViewContext();
  const handleValueChange = useCallback(
    (value: string) => {
      state.tab.set(value);
      state.pagination.goToFirstPage();
    },
    [state.tab, state.pagination]
  );
  const items = useMemo(() => {
    return tabs.map((tab) => {
      const tabChildren = tab.children ?? tab.label;
      const countChildren = tab.count || tab.count === 0 ? ` (${tab.count})` : '';
      if (countChildren) {
        return {
          children: (
            <>
              {tabChildren}
              {countChildren}
            </>
          ),
          value: tab.value,
        };
      }
      return {
        children: tabChildren,
        value: tab.value,
      };
    });
  }, [tabs]);
  return (
    <KuiTabs
      defaultValue={state.tab.state}
      onValueChange={handleValueChange}
      items={items}
      {...props}
    />
  );
}
