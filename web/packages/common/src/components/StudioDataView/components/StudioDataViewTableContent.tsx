// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import {
  TableContent as KuiTableContent,
  type TableContentProps as KuiTableContentProps,
} from '@nemo/common/src/components/DataView';
import { ReorderableTableContent } from '@nemo/common/src/components/StudioDataView/components/ReorderableTableContent/ReorderableTableContent';
import { forwardRef } from 'react';

export interface StudioDataViewTableContentProps extends Omit<
  KuiTableContentProps,
  'enableColumnReordering' | 'virtualizerConfig'
> {
  /** When true, column headers become draggable for reordering. Pinned columns are excluded and `showColumnHeaderFilters` is ignored. */
  enableColumnReordering?: boolean;
}

/**
 * The DataView Table content component. For virtualized tables, use `VirtualizedTableContent`.
 */
export const StudioDataViewTableContent = forwardRef<
  HTMLTableElement,
  StudioDataViewTableContentProps
>(({ enableColumnReordering = false, showColumnHeaderFilters, ...props }, ref) =>
  enableColumnReordering ? (
    <ReorderableTableContent {...props} ref={ref} />
  ) : (
    <KuiTableContent {...props} showColumnHeaderFilters={showColumnHeaderFilters} ref={ref} />
  )
);
StudioDataViewTableContent.displayName = 'StudioDataViewTableContent';
