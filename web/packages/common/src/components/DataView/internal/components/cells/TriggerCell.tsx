// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import type React from 'react';

import type { CellContext } from '@tanstack/react-table';

type MakeTriggerCellProps<TData> =
  | {
      onSelect: (data: TData, ctx: CellContext<TData, unknown>) => void;
      link?: never;
    }
  | {
      onSelect?: never;
      link: (props: { children: React.ReactNode; data: TData }) => React.ReactNode;
    };

/**
 * This generates a cell for triggering an action or navigating to a page. It accepts either an
 * `onSelect` function or a `link` component. If `link` is provided, the cell will render the link
 * component. If `onSelect` is provided, the cell will render a button tag with an `onClick` handler
 * set to the `onSelect` function.
 *
 * @example
 * ```ts
 * import { makeTriggerCell } from '@kui-contrib/data-view'
 * ...
 * columnHelper.accessor('name', {
 *  cell: makeTriggerCell({ link: (props) => <a href={`/data/${props.data.id}`} {...props} /> }),
 *  header: 'Tenant Name',
 * })
 * ...
 * columnHelper.accessor('name', {
 *  cell: makeTriggerCell({ onSelect: (data) => openSidePanel(data) }),
 *  header: 'Tenant Name',
 * })
 * ```
 */
export function makeTriggerCell<TData, TValue = unknown>({
  link: LinkComponent,
  onSelect,
}: MakeTriggerCellProps<TData>) {
  const TriggerCell = (cellContext: CellContext<TData, TValue>) => {
    const data = cellContext.row.original;
    const value = cellContext.getValue() as unknown as React.ReactNode;
    return LinkComponent ? (
      <span className="cursor-pointer leading-[100%] underline [&_a]:text-inherit">
        <LinkComponent data={data}>{value}</LinkComponent>
      </span>
    ) : (
      <button
        className="font-inherit max-w-full cursor-pointer truncate border-none bg-inherit p-0 leading-[100%] text-inherit underline"
        onClick={() => onSelect(data, cellContext)}
        type="button"
      >
        {value}
      </button>
    );
  };
  return TriggerCell;
}
