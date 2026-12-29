// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import {
  Checkbox,
  type TableColumnDefinition,
  type TableSort,
} from '@nvidia/foundations-react-core';
import type { SortOrder } from '@studio/components/filesets/FilesetFileExplorer/hooks/useFileActions';
import type { ExtraColumn } from '@studio/components/filesets/FilesetFileExplorer/types';
import type { FileSystemNode } from '@studio/components/FilesTable/utils';
import { useCallback, useMemo } from 'react';

/** Table column index of each sortable field. Matches the column order built below. */
const SORT_COLUMN_INDEX: Record<SortOrder['sortBy'], number> = {
  name: 1,
  size: 2,
};

function toTableSort(sortOrder: SortOrder | null): TableSort | null {
  if (!sortOrder) {
    return null;
  }
  return {
    columnIndex: SORT_COLUMN_INDEX[sortOrder.sortBy],
    direction: sortOrder.order === 'asc' ? 'ascending' : 'descending',
  };
}

function toSortOrder(sort: TableSort | null): SortOrder | null {
  if (!sort) {
    return null;
  }
  const sortBy = (Object.keys(SORT_COLUMN_INDEX) as SortOrder['sortBy'][]).find(
    (key) => SORT_COLUMN_INDEX[key] === sort.columnIndex
  );
  if (!sortBy) {
    return null;
  }
  return { sortBy, order: sort.direction === 'ascending' ? 'asc' : 'desc' };
}

export interface UseFilesetFileExplorerColumnsOptions {
  selectedItems: FileSystemNode[];
  rowContents: FileSystemNode[];
  selectAllItems: () => void;
  clearSelectedItems: () => void;
  sortOrder: SortOrder | null;
  onSortOrderChange: (sortOrder: SortOrder | null) => void;
  extraColumns?: ExtraColumn[];
}

export interface UseFilesetFileExplorerColumnsResult {
  columns: TableColumnDefinition[];
  /** Controlled `sort` for the KUI `Table`. */
  sort: TableSort | null;
  /** `onSortChange` for the KUI `Table`. */
  onSortChange: (nextSort: TableSort | null) => void;
}

export function useFilesetFileExplorerColumns({
  selectedItems,
  rowContents,
  selectAllItems,
  clearSelectedItems,
  sortOrder,
  onSortOrderChange,
  extraColumns,
}: UseFilesetFileExplorerColumnsOptions): UseFilesetFileExplorerColumnsResult {
  const sort = useMemo(() => toTableSort(sortOrder), [sortOrder]);
  const onSortChange = useCallback(
    (nextSort: TableSort | null) => onSortOrderChange(toSortOrder(nextSort)),
    [onSortOrderChange]
  );
  const columns = useMemo(
    (): TableColumnDefinition[] => [
      {
        children: (
          <Checkbox
            disabled={rowContents.length === 0}
            checked={
              rowContents.length > 0 && selectedItems.length === rowContents.length
                ? true
                : selectedItems.length > 0
                  ? 'indeterminate'
                  : false
            }
            onCheckedChange={(checked) => {
              if (checked) {
                selectAllItems();
              } else {
                clearSelectedItems();
              }
            }}
            attributes={{
              CheckboxInput: {
                'aria-label': `Select all files and directories`,
                'aria-labelledby': undefined,
              },
            }}
          />
        ),
        attributes: {
          TableHeaderCell: { style: { width: 48 } },
        },
      },
      { children: 'Name', sortable: true },
      { children: 'Size', sortable: true },
      ...(extraColumns ?? []).map((col) => ({
        children: col.header,
        attributes:
          col.width !== undefined
            ? { TableHeaderCell: { style: { width: col.width } } }
            : undefined,
      })),
      {
        children: <></>,
        attributes: {
          TableHeaderCell: { style: { width: 58 } },
        },
      },
    ],
    [selectedItems, rowContents, selectAllItems, clearSelectedItems, extraColumns]
  );
  return { columns, sort, onSortChange };
}
