// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import type React from 'react';

import type { Row } from '@tanstack/react-table';

import { Flex, Spinner } from '@nvidia/foundations-react-core';

import { StatusResult, type StatusResultProps } from './StatusResult';
import { useInnerDataViewContext } from '../state/context';

const defaultRenderLoadingState = () => (
  <Flex justify="center" align="center" className="p-density-md">
    <Spinner aria-label="Loading contents" />
  </Flex>
);

export interface CustomContentProps<TData> extends Pick<
  StatusResultProps,
  'renderErrorState' | 'renderEmptyState'
> {
  children: (args: { rows: Row<TData>[] }) => React.JSX.Element;
  /**
   * Use this to provide a custom loading state. By default we render a spinner.
   */
  renderLoadingState?: () => React.JSX.Element;
  /**
   * The associated displayMode value. If provided this will be used to determine if the content should
   * be rendered.
   */
  value?: string;
}

/**
 * @remarks
 * Manages the loading, empty, and error states and provides rows for rendering custom content such
 * as cards.
 *
 * @example
 * ```tsx
 * import * as DataView from "@kui-contrib/data-view";
 * ...
 * <DataView.Root>
 *   <DataView.Toolbar>...</DataView.Toolbar>
 *   <DataView.AppliedFilters />
 *   <DataView.CustomContent<YourDataTypeHere>>
 *     {({ rows }) => (
 *       <Grid cols={3} gap="2">
 *          // row.original is type of `YourDataTypeHere` because of the above type assignment
 *         {rows.map((row) => <Card key={row.id} data={row.original} />)}
 *       </Grid>
 *     )}
 *   </DataView.CustomContent>
 * </DataView.Root>
 * ```
 *
 * @example
 * ```tsx
 * // with automatic rendering control
 * import * as DataView from "@kui-contrib/data-view";
 * ...
 * <DataView.Root>
 *   <DataView.Toolbar>
 *     <DataView.ViewToggleButton /> // will toggle between "table" and "card" displayMode
 *   </DataView.Toolbar>
 *   <DataView.TableContent />
 *   <DataView.CustomContent value="card" />
 * </DataView.Root>
 * ```
 */
export function CustomContent<TData>({
  children,
  renderEmptyState,
  renderErrorState,
  renderLoadingState = defaultRenderLoadingState,
  value,
}: CustomContentProps<TData>) {
  const {
    state: { displayMode },
    isDataViewErrorState,
    isDataViewEmptyState,
    isDataViewLoadingState,
    table,
  } = useInnerDataViewContext();
  if (value && value !== displayMode.state) {
    return null;
  }
  if (isDataViewErrorState || isDataViewEmptyState) {
    return <StatusResult renderErrorState={renderErrorState} renderEmptyState={renderEmptyState} />;
  }
  if (isDataViewLoadingState && renderLoadingState) {
    return renderLoadingState();
  }
  return children({ rows: table.getRowModel().rows });
}
