// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { type ReactNode, useLayoutEffect, useRef, useState } from 'react';

import { flexRender, type Header } from '@tanstack/react-table';
import clsx from 'clsx';

import { childrenToText } from '@nvidia/foundations-react-core/lib';
import {
  TableHeaderCell,
  type TableHeaderCellProps,
  TableSortButton,
  type TableSortButtonProps,
} from '@nvidia/foundations-react-core';

import { ColumnHeaderFilter } from './ColumnHeaderFilter';
import { useHandleResize } from '../hooks/resizeable-columns';
import { useInnerDataViewContext } from '../state/context';
import { getHeaderId } from '../utils/header-utils';

const LABEL_CLEARS_RESIZE_HANDLE = '[--table-cell-far-inline-padding:2px]';

/**
 * @remarks
 * This is the DataView Table Column Header component. These are rendered in the table head and
 * include support for sorting and resizing.
 */
export function TableColumnHeader({
  automaticTitles,
  className,
  showColumnHeaderFilters = false,
  header,
  ...props
}: TableHeaderCellProps & {
  /**
   * Whether to automatically generate a title for the header cell.
   */
  automaticTitles: boolean;
  /**
   * Whether columns declaring `meta.filter` render a filter control in this header. Individual
   * columns can override this with `meta.filter.showInHeader`.
   */
  showColumnHeaderFilters?: boolean;
  header: Header<unknown, unknown>;
}) {
  const { isDataViewLoadingState, isDataViewErrorState } = useInnerDataViewContext();
  const children = header.isPlaceholder
    ? null
    : flexRender(header.column.columnDef.header, header.getContext());
  const headerMeta = header.column.columnDef.meta;
  const headerAlignment = headerMeta?.headerAlignment ?? headerMeta?.alignment ?? 'left';
  const headerText = childrenToText(children);
  const headerLabel = headerText || header.column.id;
  const sort = header.column.getIsSorted();
  const disabled = isDataViewLoadingState || isDataViewErrorState;
  // `isPlaceholder` headers are aria-hidden spacers for grouped columns
  const showHeaderFilter =
    !(disabled || header.isPlaceholder) &&
    !!headerMeta?.filter &&
    header.column.getCanFilter() &&
    (headerMeta.filter.showInHeader ?? showColumnHeaderFilters);
  const canSort = !header.isPlaceholder && header.column.getCanSort();
  const canResize = !(disabled || header.isPlaceholder) && header.column.getCanResize();
  return (
    <TableHeaderCell
      align={headerAlignment}
      aria-hidden={header.isPlaceholder || undefined}
      aria-sort={sort === 'asc' ? 'ascending' : sort === 'desc' ? 'descending' : undefined}
      className={clsx(
        className,
        'group',
        LABEL_CLEARS_RESIZE_HANDLE,
        'data-[pinned]:sticky data-[pinned]:z-10'
      )}
      colSpan={header.column.columns.length > 1 ? header.column.columns.length : undefined}
      data-pinned={header.column.getIsPinned() || undefined}
      id={getHeaderId(header.id)}
      title={automaticTitles ? headerText || undefined : undefined}
      {...props}
    >
      <TableHeaderControlCell
        alignment={headerAlignment}
        canSort={canSort}
        disabled={disabled && 'focusable'}
        filter={showHeaderFilter ? <ColumnHeaderFilter column={header.column} /> : undefined}
        header={header}
        isPrebuiltColumn={!!headerMeta?._isPrebuiltColumn}
      >
        {children}
      </TableHeaderControlCell>
      {canResize && (
        <ColumnResizerHandle
          className="absolute inset-y-0 -end-0.5 z-10"
          header={header}
          label={headerLabel}
        />
      )}
    </TableHeaderCell>
  );
}

function TableHeaderControlCell({
  alignment,
  canSort,
  children,
  disabled,
  filter,
  header,
  isPrebuiltColumn,
}: {
  alignment: 'left' | 'center' | 'right';
  canSort: boolean;
  children: ReactNode;
  disabled: TableSortButtonProps['disabled'];
  filter?: ReactNode;
  header: Header<unknown, unknown>;
  /** Prebuilt columns render their own control, so they opt out of the truncating text wrapper. */
  isPrebuiltColumn: boolean;
}) {
  if (!canSort) {
    return (
      <div className="gap-density-xs flex min-w-0 flex-1 items-center">
        <div
          className={clsx(
            'flex min-w-0 flex-1 items-center',
            alignment === 'left' && 'justify-start text-left',
            alignment === 'center' && 'justify-center text-center',
            alignment === 'right' && 'justify-end text-right'
          )}
        >
          {isPrebuiltColumn ? children : <span className="min-w-0 truncate">{children}</span>}
        </div>
        {filter}
      </div>
    );
  }

  return (
    <TableSortButton
      disabled={disabled}
      onClick={header.column.getToggleSortingHandler()}
      slotEnd={filter}
    >
      {children}
    </TableSortButton>
  );
}

/**
 * @remarks This component is rendered when a column is being hovered. It is slightly wider to
 * make it easier to grab and resize a column.
 */
function ColumnResizerHandle({
  className,
  header,
  label,
}: {
  className?: string;
  header: Header<unknown, unknown>;
  label: string;
}) {
  const { handleResize, handleDoubleClick, handleKeyDown } = useHandleResize(header);
  const handleRef = useRef<HTMLDivElement>(null);
  const columnSize = header.column.getSize();
  const [renderedSize, setRenderedSize] = useState(Math.round(columnSize));

  // we have to measure column width to ensure correct keyboard resizing
  useLayoutEffect(() => {
    const measuredSize = handleRef.current?.parentElement?.getBoundingClientRect().width;
    setRenderedSize(Math.round(measuredSize || columnSize));
  }, [columnSize]);

  return (
    <div
      aria-label={`Resize ${label} column`}
      aria-orientation="vertical"
      aria-valuemax={header.column.columnDef.maxSize}
      aria-valuemin={header.column.columnDef.minSize}
      aria-valuenow={renderedSize}
      className={clsx(
        className,
        'w-1 cursor-col-resize touch-none select-none',
        'after:absolute after:inset-y-0 after:left-1/2 after:w-px after:-translate-x-1/2 after:bg-[var(--border-color-base)] after:opacity-0 after:transition-opacity after:duration-[calc(150ms*var(--nv-internal-motion-scale,1))]',
        'group-hover:after:opacity-100 hover:after:w-0.5',
        'focus-visible:outline-none focus-visible:after:w-0.5 focus-visible:after:opacity-100',
        header.column.getIsResizing() && 'after:w-0.5 after:opacity-100'
      )}
      onClick={(e) => e.stopPropagation()}
      onDoubleClick={handleDoubleClick}
      onKeyDown={(event) => {
        const nextSize = handleKeyDown(event);
        if (nextSize !== undefined) {
          setRenderedSize(Math.round(nextSize));
        }
      }}
      onMouseDown={handleResize}
      onTouchStart={handleResize}
      ref={handleRef}
      role="separator"
      tabIndex={0}
    />
  );
}
