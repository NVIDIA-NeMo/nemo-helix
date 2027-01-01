// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import type { CellContext } from '@tanstack/react-table';

import type { TSFixMe } from '../../types';
import { formatSimplifiedDateTime, makeDateFormatter } from '../../utils';
import { isCellContext } from '../../utils/cell-utils';

interface DateCellProps {
  format?: string;
}

/**
 * @remarks A plugin cell to render a date for usage in date columns. Can pass format to customize the date format.
 *
 * @example
 * ```ts
 * import { DateCell } from '@kui-contrib/data-view'
 * ...
 * columnHelper.accessor('lastModified', {
 *  cell: DateCell,
 *  header: 'Last Modified',
 * }),
 * columnHelper.accessor('created', {
 * 	cell: DateCell({ format: 'YYYY-MM-DD' }),
 * 	header: 'Created',
 * })
 * ```
 */
export function DateCell<TData, TValue>(
  cellOrContext: DateCellProps | CellContext<TData, TValue>
): TSFixMe {
  if (isCellContext(cellOrContext)) {
    const value = cellOrContext.getValue() as unknown as string | undefined;
    return value && formatSimplifiedDateTime(value);
  }
  const format = cellOrContext.format;
  const formatter = format ? makeDateFormatter(format) : formatSimplifiedDateTime;
  return (context: CellContext<TData, TValue>) => {
    const value = context.getValue() as unknown as string | undefined;
    return value && formatter(value);
  };
}
