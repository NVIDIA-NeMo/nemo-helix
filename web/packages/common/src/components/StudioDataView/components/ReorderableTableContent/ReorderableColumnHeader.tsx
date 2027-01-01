// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { useSortable } from '@dnd-kit/sortable';
import { type IntentionalAny, useInnerDataViewContext } from '@nemo/common/src/components/DataView';
import {
  getCellStyle,
  useHandleResize,
} from '@nemo/common/src/components/DataView/internal/hooks/useResizableColumns';
import { getHeaderId } from '@nemo/common/src/components/DataView/internal/utils/header-utils';
import {
  getDragStyle,
  getPinnedEdgeClassName,
} from '@nemo/common/src/components/StudioDataView/components/ReorderableTableContent/utils';
import { GripEdgeVertical } from '@nemo/icons/icons';
import { TableHeaderCell, TableSortButton } from '@nvidia/foundations-react-core';
import { childrenToText } from '@nvidia/foundations-react-core/lib';
import { flexRender, type Header } from '@tanstack/react-table';
import classnames from 'classnames';
import type { JSX, ReactNode } from 'react';

interface ColumnHeaderProps {
  header: Header<IntentionalAny, unknown>;
}

interface BaseColumnHeaderProps extends ColumnHeaderProps {
  sortable?: ReturnType<typeof useSortable>;
}

const getAriaSort = ({ column }: Header<IntentionalAny, unknown>) => {
  if (!column.getCanSort()) {
    return undefined;
  }
  const sort = column.getIsSorted();
  if (!sort) {
    return 'none';
  }
  return sort === 'asc' ? 'ascending' : 'descending';
};

const ColumnResizerHandle = ({ header }: ColumnHeaderProps): JSX.Element => {
  const { handleResize, handleDoubleClick } = useHandleResize(header);
  return (
    <div
      role="presentation"
      className={classnames(
        'absolute top-0 right-0 z-10 group-hover:opacity-100',
        'h-full w-px cursor-col-resize touch-none bg-[var(--border-color-base)] opacity-0 transition-opacity select-none hover:w-0.5 hover:opacity-100',
        header.column.getIsResizing() && 'w-0.5 opacity-100'
      )}
      onClick={(event) => event.stopPropagation()}
      onDoubleClick={handleDoubleClick}
      onMouseDown={handleResize}
      onTouchStart={handleResize}
    />
  );
};

const BaseColumnHeader = ({ header, sortable }: BaseColumnHeaderProps): JSX.Element => {
  const { autoCellTooltips, isDataViewLoadingState, isDataViewErrorState } =
    useInnerDataViewContext();
  const { column } = header;
  const { meta } = column.columnDef;
  const isInteractive = !(isDataViewLoadingState || isDataViewErrorState);
  const children = (
    header.isPlaceholder ? null : flexRender(column.columnDef.header, header.getContext())
  ) as ReactNode;

  const grip = isInteractive && sortable?.listeners && (
    <button
      ref={sortable.setActivatorNodeRef}
      className="cursor-grab active:cursor-grabbing p-0.5 text-secondary hover:text-primary focus:outline-none shrink-0"
      aria-label="Drag to reorder column"
      type="button"
      {...sortable.attributes}
      {...sortable.listeners}
    >
      <GripEdgeVertical size="14" />
    </button>
  );

  return (
    <TableHeaderCell
      ref={sortable?.setNodeRef}
      align={meta?.headerAlignment ?? meta?.alignment}
      aria-sort={isInteractive ? getAriaSort(header) : undefined}
      className={classnames(
        'relative',
        getPinnedEdgeClassName(column),
        'group',
        'data-[pinned]:sticky data-[pinned]:z-10',
        sortable?.isDragging && 'opacity-50'
      )}
      colSpan={column.columns.length > 1 ? column.columns.length : undefined}
      data-pinned={column.getIsPinned() || undefined}
      id={getHeaderId(header.id)}
      title={autoCellTooltips ? childrenToText(children) || undefined : undefined}
      // eslint-disable-next-line no-restricted-syntax -- drag transforms and column widths are dynamic
      style={{
        ...(sortable && getDragStyle(sortable)),
        ...getCellStyle({ column, disableAutoSizing: false }),
      }}
    >
      {isInteractive && column.getCanSort() ? (
        <TableSortButton onClick={column.getToggleSortingHandler()} slotEnd={grip}>
          {children}
        </TableSortButton>
      ) : (
        <>
          {grip}
          {children}
        </>
      )}
      {isInteractive && column.getCanResize() && <ColumnResizerHandle header={header} />}
    </TableHeaderCell>
  );
};

const SortableColumnHeader = ({ header }: ColumnHeaderProps): JSX.Element => {
  const sortable = useSortable({ id: header.column.id });
  return <BaseColumnHeader header={header} sortable={sortable} />;
};

export const ReorderableColumnHeader = ({ header }: ColumnHeaderProps): JSX.Element =>
  header.column.getIsPinned() ? (
    <BaseColumnHeader header={header} />
  ) : (
    <SortableColumnHeader header={header} />
  );
