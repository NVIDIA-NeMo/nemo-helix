// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import type { CellContext } from '@tanstack/react-table';

/**
 * @remarks The default cell rendered for columns. Renders the value or a dash if the value is undefined.
 *
 * @example
 * ```ts
 * import { DefaultCell } from '@kui-contrib/data-view'
 * ...
 * columnHelper.accessor('name', {
 *  cell: DefaultCell,
 *  header: 'Name',
 * })
 * ```
 */
export function DefaultCell<TData, TValue>(cellContext: CellContext<TData, TValue>) {
  const value = cellContext.getValue();
  if (value === null || value === undefined || value === '') {
    return '-';
  }
  return value;
}
