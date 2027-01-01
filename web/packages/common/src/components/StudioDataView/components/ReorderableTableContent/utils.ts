// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import type { useSortable } from '@dnd-kit/sortable';
import { CSS } from '@dnd-kit/utilities';
import type { IntentionalAny } from '@nemo/common/src/components/DataView';
import type { Column, Table } from '@tanstack/react-table';
import type { CSSProperties } from 'react';

type SortableMotion = Pick<
  ReturnType<typeof useSortable>,
  'isDragging' | 'transform' | 'transition'
>;

export const getColumnOrder = (table: Table<IntentionalAny>): string[] => {
  const { columnOrder } = table.getState();
  return columnOrder.length ? columnOrder : table.getVisibleLeafColumns().map(({ id }) => id);
};

export const getPinnedEdgeClassName = (column: Column<IntentionalAny>) => ({
  'shadow-[inset_-4px_0_4px_-4px_var(--color-gray-400)]': column.getIsLastColumn('left'),
  'shadow-[inset_4px_0_4px_-4px_var(--color-gray-400)]': column.getIsFirstColumn('right'),
});

export const getDragStyle = ({
  isDragging,
  transform,
  transition,
}: SortableMotion): CSSProperties => ({
  opacity: isDragging ? 0.8 : 1,
  position: 'relative',
  transform: CSS.Translate.toString(transform),
  transition: transition ?? 'width transform 0.2s ease-in-out',
  zIndex: isDragging ? 1 : 0,
});
