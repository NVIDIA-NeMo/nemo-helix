// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import type { ReactNode } from 'react';

import { type Cell, type CellContext, flexRender, type Row } from '@tanstack/react-table';

import { childrenToText } from '@nvidia/foundations-react-core/lib';

import type { IntentionalAny } from '../types';

/**
 * Renders the cell for the given row & columnId. This is useful if you are trying to reuse your
 * cell rendering logic manually - for example, if you were rendering your cell again in a Card
 * format instead.
 */
export function renderCell(row: Row<IntentionalAny>, columnId: string): ReactNode {
  const columns = row._getAllCellsByColumnId();
  const cell = columns[columnId];
  if (!cell) {
    console.error(
      `DataView - no cell with columnId ${columnId} can be found, available cells:`,
      columns
    );
    return null;
  }
  return flexRender(cell.column.columnDef.cell, cell.getContext());
}

/**
 * A convenience function to create a cell renderer function that can be used in the `cell` prop of a column definition.
 * This handles the typing of the cell context for you.
 *
 * @example
 * ```tsx
 * const StatusCell = makeCell(({ value }) => {
 *  return <Badge>{value}</Badge>
 * })
 * ...
 * [accessor('status', { cell: StatusCell })...]
 * ```
 */
export function makeCell(
  cellRenderFunction: <TData, TValue>(cellContext: CellContext<TData, TValue>) => ReactNode
) {
  return cellRenderFunction;
}

/**
 * @remarks
 * Resolves if the given cell context is a cell context or not.
 */
export function isCellContext<TData, TValue, TOther>(
  cellOrContext: TOther | CellContext<TData, TValue>
): cellOrContext is CellContext<TData, TValue> {
  return (cellOrContext as CellContext<TData, TValue>).getValue !== undefined;
}

/**
 * @remarks
 * Returns the title to be used for a cell
 */
export function getCellTitle(cell: Cell<unknown, unknown>): string | undefined {
  const columnMeta = cell.column.columnDef.meta;
  const columnTooltip = columnMeta?.title ?? columnMeta?.tooltip;
  if (columnTooltip === false) {
    return undefined;
  }
  if (columnTooltip) {
    return columnTooltip(cell);
  }
  const value = cell.getValue() as
    | string
    | number
    | boolean
    | null
    | undefined
    | Record<string, unknown>;
  if (
    value === null ||
    value === undefined ||
    (typeof value === 'string' && value.trim() === '') ||
    (typeof value === 'number' && isNaN(value)) ||
    (typeof value === 'object' && Object.keys(value).length === 0)
  ) {
    return undefined;
  }
  return childrenToText(value as ReactNode);
}
