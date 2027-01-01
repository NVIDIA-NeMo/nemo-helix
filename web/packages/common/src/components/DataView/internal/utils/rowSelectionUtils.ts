// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import type { ChangeEvent } from 'react';

import type { Row, Table } from '@tanstack/react-table';

const rowSelectionAnchorByTable = new WeakMap<Table<unknown>, string>();

/**
 * @remarks
 * Selects or deselects every selectable row between two row indices in the current row model.
 */
export function selectRowsInRange<TData>(
  table: Table<TData>,
  anchorRowId: string,
  targetRowId: string,
  selected: boolean
) {
  const rows = table.getRowModel().rows;
  const anchorIndex = rows.findIndex((row) => row.id === anchorRowId);
  const targetIndex = rows.findIndex((row) => row.id === targetRowId);

  if (anchorIndex < 0 || targetIndex < 0) {
    return false;
  }

  const start = Math.min(anchorIndex, targetIndex);
  const end = Math.max(anchorIndex, targetIndex);

  table.setRowSelection((old) => {
    const rowSelection = { ...old };
    for (let index = start; index <= end; index++) {
      const row = rows[index];
      if (!row?.getCanSelect()) {
        continue;
      }
      if (selected) {
        rowSelection[row.id] = true;
      } else {
        delete rowSelection[row.id];
      }
    }
    return rowSelection;
  });

  return true;
}

/**
 * @remarks
 * Handles checkbox change for a row selection cell, including shift-click range selection within
 * the current page of rows.
 */
export function handleRowSelectionChange<TData>(
  table: Table<TData>,
  row: Row<TData>,
  event: ChangeEvent<HTMLInputElement>
) {
  if (!row.getCanSelect()) {
    return;
  }

  const selected = event.target.checked;
  const anchorRowId = rowSelectionAnchorByTable.get(table as Table<unknown>);
  const isShiftClick =
    'shiftKey' in event.nativeEvent && (event.nativeEvent as MouseEvent).shiftKey;

  if (
    isShiftClick &&
    anchorRowId &&
    anchorRowId !== row.id &&
    selectRowsInRange(table, anchorRowId, row.id, selected)
  ) {
    rowSelectionAnchorByTable.set(table as Table<unknown>, row.id);
    return;
  }

  row.toggleSelected(selected);
  rowSelectionAnchorByTable.set(table as Table<unknown>, row.id);
}
