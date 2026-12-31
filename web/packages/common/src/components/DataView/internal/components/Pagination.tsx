// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import type React from 'react';

import clsx from 'clsx';

import {
  Flex,
  PaginationArrowButton,
  PaginationControlsGroup,
  PaginationNavigationGroup,
  PaginationPageInput,
  PaginationPageList,
  PaginationPageSizeSelect,
  PaginationRoot,
  type PaginationRootProps,
  Text,
} from '@nvidia/foundations-react-core';

import { useInnerDataViewContext } from '../state/context';

export interface DataViewPaginationProps extends Omit<PaginationRootProps, 'totalItems'> {
  /**
   * For maximum control of the pagination structure you can treat `DataView.Pagination` as only a
   * state provider and pass your own pagination components as `children`.
   *
   * @example
   * ```tsx
   * import { Divider } from "@nvidia/foundations-react-core/Divider";
   * import {
   *   PaginationControlsGroup,
   *   PaginationItemRangeText,
   *   PaginationPageSizeSelect,
   * } from "@nvidia/foundations-react-core/Pagination";
   *
   * <DataView.Pagination>
   *   <PaginationControlsGroup>
   *     <PaginationPageSizeSelect />
   *     <Divider orientation="vertical" width="small" />
   *     <PaginationItemRangeText />
   *   </PaginationControlsGroup>
   * </DataView.Pagination>
   * ```
   */
  children?: React.JSX.Element;
  /**
   * Whether to show the first and last page buttons
   * @defaultValue true
   */
  showFirstAndLastButtons?: boolean;
  /**
   * Whether to show the go to page input
   * @defaultValue true
   */
  showGoToPage?: boolean;
  /**
   * Whether to show the items per page select
   * @defaultValue true
   */
  showItemsPerPage?: boolean;
  /**
   * Whether to show the pagination component while in an empty state
   * @defaultValue false
   */
  showWhileEmpty?: boolean;
  /**
   * Whether to show the pagination component while in an error state
   * @defaultValue false
   */
  showWhileError?: boolean;
  /**
   * Whether to show the pagination component while in a loading state
   * @defaultValue false
   */
  showWhileLoading?: boolean;
  /**
   * Whether to show the pagination component while the number of items is less than the page size
   * @defaultValue false
   */
  showWhileLessThanPageSize?: boolean;
}

/**
 * A pagination component for the DataView. Should be rendered below the Table content.
 *
 * If the pagination options provided are insufficient you can pass your own pagination components
 * as `children`. See the example on {@link DataViewPaginationProps.children} for an example.
 *
 * @see {@link DataViewPaginationProps}
 *
 * @example
 * ```tsx
 * import * as DataView from "@kui-contrib/data-view";
 * ...
 * <DataView.Root>
 *   <DataView.TableContent />
 *   <DataView.Pagination />
 * </DataView.Root>
 * ```
 */
export function Pagination({
  className,
  children,
  showFirstAndLastButtons = true,
  showGoToPage = true,
  showItemsPerPage = true,
  showWhileError = false,
  showWhileEmpty = false,
  showWhileLoading = false,
  showWhileLessThanPageSize = false,
  ...props
}: DataViewPaginationProps) {
  const {
    state: { pagination },
    table,
    totalCount: controlledCount,
    isDataViewLoadingState,
    isDataViewEmptyState,
    isDataViewErrorState,
  } = useInnerDataViewContext();
  if (!showWhileLoading && isDataViewLoadingState) {
    return null;
  }
  if (!showWhileEmpty && isDataViewEmptyState) {
    return null;
  }
  if (!showWhileError && isDataViewErrorState) {
    return null;
  }
  /**
   * Default to passed in totalCount prop when provided for controlled pagination - otherwise use
   * the table's total count
   */
  const count = controlledCount ?? table.getRowCount();
  const currentPage = pagination.state.pageIndex + 1;
  const pageSize = pagination.state.pageSize;

  // if fewer items than page size, hide the pagination but not if the page size was changed to be less than the count
  // or if showWhileLessThanPageSize is true
  if (
    !showWhileLessThanPageSize &&
    count < pageSize &&
    // if the page size is changed to be greater than the count, continue to show the pagination
    // so users can change it back and it doesn't just disappear
    !pagination.isPageSizeDirty
  ) {
    return null;
  }

  return (
    <PaginationRoot
      className={clsx('data-view-pagination @container', className)}
      totalItems={count}
      page={currentPage}
      pageSize={pageSize}
      onPageSizeChange={(pageSize) => {
        table.setPageSize(pageSize);
      }}
      onPageChange={(page) => {
        table.setPageIndex(page - 1);
      }}
      {...props}
    >
      {children ?? (
        <>
          {showItemsPerPage && (
            <PaginationControlsGroup className="flex-1 @max-3xl:!hidden">
              <PaginationPageSizeSelect />
              <Text lineHeight="100">Items</Text>
            </PaginationControlsGroup>
          )}
          <PaginationNavigationGroup className="flex-1 justify-center">
            {showFirstAndLastButtons && <PaginationArrowButton direction="first" />}
            <PaginationArrowButton direction="previous" />
            <PaginationPageList className="@max-md:!hidden" />
            <PaginationArrowButton direction="next" />
            {showFirstAndLastButtons && <PaginationArrowButton direction="last" />}
          </PaginationNavigationGroup>
          {showGoToPage && (
            <Flex className="flex-1 @max-3xl:!hidden" gap="density-md" align="center" justify="end">
              <Text lineHeight="100">Go to</Text>
              <PaginationPageInput />
            </Flex>
          )}
        </>
      )}
    </PaginationRoot>
  );
}

/**
 * @remarks
 * Displays the total count of items in the DataView.
 */
export function PaginationStatus({
  className,
  text = { singular: 'Result', plural: 'Results' },
  ...props
}: {
  text?: { singular: string; plural: string };
} & React.ComponentPropsWithoutRef<'span'>) {
  const {
    table,
    totalCount: controlledCount,
    isDataViewErrorState,
    isDataViewLoadingState,
  } = useInnerDataViewContext();
  /**
   * Default to passed in totalCount prop when provided for controlled pagination - otherwise use
   * the table's total count
   */
  const count = controlledCount || table.getExpandedRowModel().flatRows.length;
  if (count === undefined || isDataViewLoadingState || isDataViewErrorState) {
    return null;
  }
  const suffix = count === 1 ? text.singular : text.plural;
  return (
    <Text
      className={clsx('hide-mobile text-secondary p-2 text-nowrap', className)}
      kind="body/regular/md"
      {...props}
    >
      {count ?? '-'} {suffix}
    </Text>
  );
}
