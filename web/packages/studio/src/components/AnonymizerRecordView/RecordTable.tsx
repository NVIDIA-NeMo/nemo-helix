// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import * as DataView from '@nemo/common/src/components/DataView/internal';
import { StudioDataView } from '@nemo/common/src/components/DataView/StudioDataView';
import { useEffect, useMemo, type ComponentProps } from 'react';

const RECORD_TABLE_PAGE_SIZE = 20;

export type RecordTableColumns<T extends object> = ComponentProps<
  typeof StudioDataView<T>
>['makeColumns'];

interface RecordTableProps<T extends object> {
  readonly rows: readonly T[];
  readonly makeColumns: RecordTableColumns<T>;
}

/** Pages client-side with local state, so several can share a modal without touching the URL. */
export const RecordTable = <T extends object>({ rows, makeColumns }: RecordTableProps<T>) => {
  const dataViewState = DataView.useDataViewState({
    pagination: { pageSize: RECORD_TABLE_PAGE_SIZE },
  });

  const { pageIndex: requestedPage, pageSize } = dataViewState.pagination.state;
  const lastPageIndex = Math.max(Math.ceil(rows.length / pageSize) - 1, 0);
  const pageIndex = Math.min(requestedPage, lastPageIndex);

  const setPagination = dataViewState.pagination.set;
  useEffect(() => {
    if (requestedPage > lastPageIndex) {
      setPagination((prev) => ({ ...prev, pageIndex: lastPageIndex }));
    }
  }, [requestedPage, lastPageIndex, setPagination]);

  const pageRows = useMemo(
    () => rows.slice(pageIndex * pageSize, (pageIndex + 1) * pageSize),
    [rows, pageIndex, pageSize]
  );

  return (
    <StudioDataView<T>
      dataViewState={dataViewState}
      makeColumns={makeColumns}
      maxTwoLines={false}
      attributes={{
        DataViewRoot: { data: pageRows, totalCount: rows.length },
        DataViewPagination: { showWhileEmpty: false, showWhileLessThanPageSize: false },
      }}
    />
  );
};
