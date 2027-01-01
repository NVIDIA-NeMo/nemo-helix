// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import type React from 'react';

import { Button, type ButtonProps } from '@nvidia/foundations-react-core';
import { Apps, LayoutRows } from '@nemo/icons/icons';

import { useInnerDataViewContext } from '../state/context';

export const DEFAULT_VIEW_ITEMS = [
  {
    children: 'Table View',
    slotLeft: <LayoutRows variant="fill" />,
    value: 'table',
  },
  {
    children: 'Card View',
    slotLeft: <Apps variant="fill" />,
    value: 'card',
  },
];

/**
 * @remarks A button to toggle the different display modes for your DataView. On click it will cycle
 * through the different display modes in the order they are defined in the `items` prop.
 *
 * @example
 * ```tsx
 * // for default "table" and "card" views
 * import * as DataView from "@kui-contrib/data-view";
 * ...
 * <DataView.Root>
 *   <DataView.Toolbar>
 *     ...
 *     <DataView.ViewToggleButton />
 *   </DataView.Toolbar>
 *   <DataView.TableContent />
 * </DataView.Root>
 * ```
 *
 * @example
 * ```tsx
 * // for custom views override the `items` prop
 * import * as DataView from "@kui-contrib/data-view";
 * ...
 * <DataView.Root>
 *   <DataView.Toolbar>
 *     ...
 *     <DataView.ViewToggleButton items={[
 * 	     { children: "Grid View", slotLeft: <Grid variant="fill" />, value: "grid" },
 * 	     { children: "Graph View", slotLeft: <Graph variant="fill" />, value: "graph" },
 *     ]} />
 *   </DataView.Toolbar>
 *   <DataView.CustomContent>
 *     {displayMode === "grid" ? <GridContent /> : <GraphContent />}
 *   </DataView.CustomContent>
 * </DataView.Root>
 * ```
 */
export function ViewToggleButton({
  items = DEFAULT_VIEW_ITEMS,
  ...props
}: Omit<ButtonProps, 'children'> & {
  /**
   * The possible views to toggle between. By default this assumes you want to toggle between "table"
   * and "card" views. If you want to toggle between other or more views, you can override this prop.
   *
   * @defaultValue {@link DEFAULT_VIEW_ITEMS}
   */
  items?: {
    /**
     * The label to display for the view. Rendered when there is enough space.
     */
    children: string;
    /**
     * The icon to display for the view. Always rendered.
     */
    slotLeft: React.JSX.Element;
    /**
     * The value to set when the view is toggled to.
     */
    value: string;
  }[];
}) {
  const {
    state: { displayMode },
  } = useInnerDataViewContext();
  const currentViewIndex = Math.max(
    0,
    items.findIndex((item) => item.value === displayMode.state)
  );
  const nextViewIndex = (currentViewIndex + 1) % items.length;
  // visually indicate the next view
  const content = items[nextViewIndex];
  return (
    <Button
      aria-label="Toggle view"
      onClick={() => {
        if (items[nextViewIndex]) {
          displayMode.set(items[nextViewIndex].value);
        }
      }}
      kind="tertiary"
      {...props}
    >
      {content?.slotLeft}
      <span className="hide-mobile">{content?.children}</span>
    </Button>
  );
}
