// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import React from 'react';

import type { CellContext, NoInfer } from '@tanstack/react-table';

import { Tooltip } from '@nvidia/foundations-react-core';

import type { TSFixMe } from '../../types';
import { isCellContext } from '../../utils/cell-utils';

function copyToClipboard(value: string | undefined) {
  if (value) {
    navigator.clipboard.writeText(value);
  }
}

type CellComponent<TData, TValue> = (ctx: CellContext<TData, TValue>) => TSFixMe;

function CopyButtonWrapper({
  children,
  value,
}: {
  children: React.JSX.Element;
  value: NoInfer<unknown>;
}) {
  const [isCopied, setIsCopied] = React.useState(false);
  const handleClick = React.useCallback(() => {
    copyToClipboard(value as string | undefined);
    setIsCopied(true);
    setTimeout(() => setIsCopied(false), 1000);
  }, [value]);
  return (
    <Tooltip
      slotContent={isCopied ? `Copied "${value}" to clipboard` : 'Click to copy'}
      open={isCopied ? isCopied : undefined}
    >
      <button
        className="hover:bg-interaction-hover inline-block max-w-full truncate border-none bg-transparent p-0 [text-align:inherit] transition-colors duration-[calc(250ms*var(--nv-internal-motion-scale,1))] ease-out select-text"
        onClick={handleClick}
      >
        {children}
      </button>
    </Tooltip>
  );
}

/**
 * @remarks A plugin cell to render a copy button for usage in columns. This can be used to wrap
 * other cells, or used directly as a cell.
 *
 * @example
 * ```ts
 * import { CopyCell } from '@kui-contrib/data-view'
 * ...
 * columnHelper.accessor('id', {
 *   cell: CopyCell,
 *   header: 'ID',
 * }),
 * columnHelper.accessor('lastModified', {
 *   cell: CopyCell(DateCell),
 *   header: 'Last Modified',
 * })
 * ```
 */
export function CopyCell<TData, TValue>(
  cellOrContext: CellComponent<TData, TValue> | CellContext<TData, TValue>
): TSFixMe {
  if (isCellContext(cellOrContext)) {
    const value = cellOrContext.getValue() as unknown as string | number | undefined;
    return (
      <CopyButtonWrapper value={value}>{value as unknown as React.JSX.Element}</CopyButtonWrapper>
    );
  }
  const CellWithCopy = (context: CellContext<TData, TValue>) => (
    <CopyButtonWrapper value={context.getValue()}>{cellOrContext(context)}</CopyButtonWrapper>
  );
  return CellWithCopy;
}
