// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import * as DataView from '@nemo/common/src/components/DataView/internal';
import { DEFAULT_PAGE_SIZE_OPTIONS } from '@nemo/common/src/constants/pagination';
import {
  PaginationArrowButton,
  PaginationControlsGroup,
  PaginationDivider,
  PaginationItemRangeText,
  PaginationNavigationGroup,
  PaginationPageCountText,
  PaginationPageInput,
  PaginationPageSizeSelect,
  Text,
} from '@nvidia/foundations-react-core';
import type { ComponentProps, JSX } from 'react';

export interface StudioDataViewPaginationProps extends ComponentProps<typeof DataView.Pagination> {
  isEmpty: boolean;
}

export function StudioDataViewPagination({
  isEmpty,
  className,
  ...props
}: StudioDataViewPaginationProps): JSX.Element {
  return (
    <DataView.Pagination
      className={className ?? 'bg-surface-raised px-density-2xl py-density-lg'}
      showItemsPerPage
      showWhileEmpty
      showWhileLessThanPageSize
      pageSizeOptions={DEFAULT_PAGE_SIZE_OPTIONS}
      {...props}
    >
      <>
        <PaginationControlsGroup>
          <Text className="@max-2xl:hidden">Items per page</Text>
          <PaginationPageSizeSelect />
          {!isEmpty && (
            <>
              <PaginationDivider className="@max-lg:hidden" />
              <PaginationItemRangeText className="@max-lg:hidden" />
            </>
          )}
        </PaginationControlsGroup>
        <PaginationNavigationGroup className="gap-2">
          <PaginationArrowButton direction="first" />
          <PaginationArrowButton direction="previous" />
          <PaginationPageInput />
          <PaginationPageCountText pageCountTextFormatFn={(pageMeta) => `of ${pageMeta.total}`} />
          <PaginationArrowButton direction="next" />
          <PaginationArrowButton direction="last" />
        </PaginationNavigationGroup>
      </>
    </DataView.Pagination>
  );
}
