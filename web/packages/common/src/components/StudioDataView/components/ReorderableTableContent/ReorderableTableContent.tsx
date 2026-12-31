// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import {
  closestCenter,
  DndContext,
  type DragEndEvent,
  KeyboardSensor,
  MouseSensor,
  TouchSensor,
  useSensor,
  useSensors,
} from '@dnd-kit/core';
import { restrictToHorizontalAxis } from '@dnd-kit/modifiers';
import {
  arrayMove,
  horizontalListSortingStrategy,
  SortableContext,
  sortableKeyboardCoordinates,
} from '@dnd-kit/sortable';
import {
  StatusResult,
  type TableContentProps as KuiTableContentProps,
  useInnerDataViewContext,
} from '@nemo/common/src/components/DataView';
import { getColumnWidths } from '@nemo/common/src/components/DataView/internal/hooks/resizeable-columns';
import { ReorderableColumnHeader } from '@nemo/common/src/components/StudioDataView/components/ReorderableTableContent/ReorderableColumnHeader';
import { ReorderableTableBody } from '@nemo/common/src/components/StudioDataView/components/ReorderableTableContent/ReorderableTableBody';
import { getColumnOrder } from '@nemo/common/src/components/StudioDataView/components/ReorderableTableContent/utils';
import { TableHead, TableRoot, TableRow } from '@nvidia/foundations-react-core';
import classnames from 'classnames';
import { type CSSProperties, forwardRef, useCallback, useMemo } from 'react';

type ReorderableTableContentProps = Omit<
  KuiTableContentProps,
  'enableColumnReordering' | 'showColumnHeaderFilters' | 'virtualizerConfig'
>;

const TABLE_VARIABLES = {
  '--subrow-indent': 'var(--spacing-density-3xl)',
} as CSSProperties;

export const ReorderableTableContent = forwardRef<HTMLTableElement, ReorderableTableContentProps>(
  (
    {
      className,
      rowLimit,
      renderEmptyState,
      renderErrorState,
      slotStatusResult,
      style,
      stickyTableHeader = false,
      ...props
    },
    ref
  ) => {
    const { isDataViewEmptyState, isDataViewErrorState, state, table } = useInnerDataViewContext();
    const hasPinnedColumns = Object.keys(state.columnPinning.state).length > 0;
    const { columnSizing } = table.getState();
    const tableColumns = table.getAllColumns();
    const columnWidths = useMemo(
      () =>
        getColumnWidths({
          columnSizing,
          columns: tableColumns,
          disableAutoSizing: hasPinnedColumns,
        }),
      // eslint-disable-next-line react-hooks/exhaustive-deps -- only re-compute when column count changes, not on every column reference
      [hasPinnedColumns, columnSizing, tableColumns.length]
    );
    const sensors = useSensors(
      useSensor(MouseSensor, {}),
      useSensor(TouchSensor, {}),
      useSensor(KeyboardSensor, { coordinateGetter: sortableKeyboardCoordinates })
    );
    const handleDragEnd = useCallback(
      ({ active, over }: DragEndEvent) => {
        if (!over || active.id === over.id) {
          return;
        }
        const columnOrder = getColumnOrder(table);
        const oldIndex = columnOrder.indexOf(String(active.id));
        const newIndex = columnOrder.indexOf(String(over.id));
        if (oldIndex === -1 || newIndex === -1) {
          return;
        }
        table.setColumnOrder(arrayMove(columnOrder, oldIndex, newIndex));
      },
      [table]
    );

    if (state.displayMode.state !== 'table') {
      return null;
    }

    return (
      <DndContext
        collisionDetection={closestCenter}
        modifiers={[restrictToHorizontalAxis]}
        onDragEnd={handleDragEnd}
        sensors={sensors}
      >
        <div className="min-h-fit w-full overflow-auto">
          <TableRoot
            className={classnames(
              className,
              'w-full overflow-auto',
              '[&_thead,&_thead_th,td]:bg-surface-base [&_tbody_tr]:data-[is-subrow]:bg-surface-raised [&_tbody_tr]:data-[is-subrow]:[&_td]:bg-surface-raised',
              '[&_tbody_tr]:hover:[&,&>td]:bg-gray-025 dark:[&_tbody_tr]:hover:[&,&>td]:bg-gray-900',
              '[&_tbody_tr]:data-[highlight]:[&,&>td]:bg-gray-050 dark:[&_tbody_tr]:data-[highlight]:[&,&>td]:bg-gray-800'
            )}
            ref={ref}
            // eslint-disable-next-line no-restricted-syntax -- column widths are dynamic via CSS variables
            style={{ ...TABLE_VARIABLES, ...columnWidths, ...style }}
            {...props}
          >
            <TableHead className={classnames(stickyTableHeader && 'sticky top-0 z-10')}>
              {table.getHeaderGroups().map((headerGroup) => (
                <TableRow key={headerGroup.id}>
                  <SortableContext
                    items={getColumnOrder(table)}
                    strategy={horizontalListSortingStrategy}
                  >
                    {headerGroup.headers.map((header) => (
                      <ReorderableColumnHeader key={header.id} header={header} />
                    ))}
                  </SortableContext>
                </TableRow>
              ))}
            </TableHead>
            {!isDataViewEmptyState && !isDataViewErrorState && (
              <ReorderableTableBody rowLimit={rowLimit} />
            )}
          </TableRoot>
          {slotStatusResult ?? (
            <StatusResult renderEmptyState={renderEmptyState} renderErrorState={renderErrorState} />
          )}
        </div>
      </DndContext>
    );
  }
);
ReorderableTableContent.displayName = 'ReorderableTableContent';
