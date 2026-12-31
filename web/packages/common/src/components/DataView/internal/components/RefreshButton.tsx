// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { Button, type ButtonProps } from '@nvidia/foundations-react-core';
import { CircleTick, Refresh } from '@nemo/icons/icons';

/**
 * @remarks
 * A refresh button for the table. If the table is fetching data, a spinner will be
 * displayed instead. Intended for use within `DataView.Toolbar`
 *
 * @example
 * ```tsx
 * import * as DataView from "@kui-contrib/data-view";
 * ...
 * <DataView.Root>
 *   <DataView.Toolbar>
 *     <DataView.RefreshButton isFetching={isFetching} onClick={refetch} />
 *   </DataView.Toolbar>
 *   <DataView.TableContent />
 * </DataView.Root>
 * ```
 */
export function RefreshButton({
  disabled,
  isFetching,
  ...props
}: {
  /**
   * Whether the table is fetching data. If true the button will be disabled and render a loading
   * spinner.
   */
  isFetching: boolean;
  /**
   * The function to call when the button is clicked. This should trigger a refetch of the table data.
   */
  onClick: () => void;
} & Omit<ButtonProps, 'onClick'>) {
  return (
    <Button
      aria-label={isFetching ? 'Loading data' : 'Refresh data'}
      disabled={disabled || (isFetching && 'focusable')}
      kind="tertiary"
      {...props}
    >
      {isFetching ? (
        <CircleTick className="animate-spin" variant="fill" />
      ) : (
        <Refresh variant="fill" />
      )}
      <span className="hide-mobile">Refresh</span>
    </Button>
  );
}
