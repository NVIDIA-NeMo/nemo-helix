// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import type React from 'react';

import type { Column, ColumnSizingState, Header } from '@tanstack/react-table';

import { DEFAULT_COLUMN } from './useCustomReactTable';
import { useInnerDataViewContext } from '../state/context';
import { getHeaderId } from '../utils/header-utils';

type ColumnSizeCssVariable = `--col-${string}-size`;

/**
 * @remarks Get the CSS width for a column
 */
function getColumnWidth(id: string) {
  const escapedId = id.replace(/[^\w-]/g, (char) => `\\${char}`);
  const variable: ColumnSizeCssVariable = `--col-${escapedId}-size`;
  return `calc(var(${variable}) * 1px)`;
}

function isColumnAutoSized(column: Column<unknown, unknown>, columnSizing: ColumnSizingState) {
  return !(columnSizing[column.id] || column.columnDef.meta?._isSizeInitialized);
}

export function getCellStyle({
  column,
  disableAutoSizing,
}: {
  column: Column<unknown, unknown>;
  disableAutoSizing: boolean;
}): React.CSSProperties {
  // when a table is virtualized columns cannot be auto-sized to their content - in that case we
  // fallback to react-table's system for sizing
  const width = disableAutoSizing ? column.getSize() : getColumnWidth(column.id);
  const cellStyle: React.CSSProperties = {
    minWidth: width,
    width,
    // set max width so users can shrink column to something smaller than content
    maxWidth: width,
  };
  if (column.getIsPinned() === 'left') {
    cellStyle.left = column.getStart('left');
  } else if (column.getIsPinned() === 'right') {
    cellStyle.right = column.getAfter('right');
  }
  return cellStyle;
}

/**
 * Pre-calculate the CSS variables for column size per column - doing it this way allows us to avoid
 * calling `column.getSize()` on every render for every header and cell(expensive).
 */
export function getColumnWidths({
  columnSizing,
  columns,
  disableAutoSizing,
}: {
  columnSizing: ColumnSizingState;
  columns: Column<unknown, unknown>[];
  disableAutoSizing?: boolean;
}) {
  const colSizes: Record<string, number | 'auto'> = {};
  columns.forEach((column) => {
    const shouldUseTableSize = disableAutoSizing || !isColumnAutoSized(column, columnSizing);
    colSizes[`--col-${column.id}-size` satisfies ColumnSizeCssVariable] = shouldUseTableSize
      ? column.getSize()
      : 'auto';
  });
  return colSizes;
}

export function useHandleResize(header: Header<unknown, unknown>) {
  const { table } = useInnerDataViewContext();
  const resizeColumnWithKeyboard = (event: React.KeyboardEvent<HTMLElement>) => {
    if (
      event.key !== 'ArrowLeft' &&
      event.key !== 'ArrowRight' &&
      event.key !== 'Home' &&
      event.key !== 'End'
    ) {
      return;
    }

    event.preventDefault();
    event.stopPropagation();

    const renderedWidth = event.currentTarget.parentElement?.getBoundingClientRect().width;
    const currentWidth = renderedWidth || header.column.getSize();
    const step = event.shiftKey ? 50 : 5;
    const minSize = header.column.columnDef.minSize ?? 0;
    const maxSize = header.column.columnDef.maxSize ?? Number.MAX_SAFE_INTEGER;
    const endTarget =
      header.column.columnDef.maxSize ??
      table.options.defaultColumn?.maxSize ??
      DEFAULT_COLUMN.maxSize;
    const isRtl = getComputedStyle(event.currentTarget).direction === 'rtl';
    const direction = (event.key === 'ArrowRight' ? 1 : -1) * (isRtl ? -1 : 1);
    const nextWidth =
      event.key === 'Home'
        ? minSize
        : event.key === 'End'
          ? endTarget
          : Math.min(maxSize, Math.max(minSize, currentWidth + direction * step));

    table.setColumnSizing((columnSizing) => ({
      ...columnSizing,
      [header.column.id]: nextWidth,
    }));

    return nextWidth;
  };

  return {
    handleResize: (event: unknown) => {
      const isAutoSizedColumn = isColumnAutoSized(header.column, table.getState().columnSizing);
      if (isAutoSizedColumn) {
        /**
         * When resizing a column that is "auto" sized, we need to first set the column to a fixed width
         * that matches the current column width. Without this the column will jump when being resized
         * from its current width to "150px" - the default width from Tanstack Table.
         */
        const element = document.getElementById(getHeaderId(header.id));
        const elementWidth = element?.getBoundingClientRect().width;
        if (elementWidth) {
          table.setColumnSizing((columnSizingInfo) => {
            columnSizingInfo[header.id] = elementWidth;
            return columnSizingInfo;
          });
        }
      }
      const handler = header.getResizeHandler();
      handler(event);
    },
    handleDoubleClick: () => {
      header.column.resetSize();
    },
    handleKeyDown: resizeColumnWithKeyboard,
  };
}
