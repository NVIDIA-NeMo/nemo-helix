// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { jsonFilter } from '@nemo/common/src/api/filterOperators';
import * as DataView from '@nemo/common/src/components/DataView/internal';
import { StudioDataView } from '@nemo/common/src/components/DataView/StudioDataView';
import { RelativeTime } from '@nemo/common/src/components/RelativeTime';
import { StatusBadge } from '@nemo/common/src/components/StatusBadge';
import { useRowNavigation } from '@nemo/common/src/hooks/useRowNavigation';
import { useAnonymizerListEvaluateJobs } from '@nemo/sdk/generated/anonymizer/anonymizer';
import {
  type EvaluateJob,
  type EvaluateJobsListFilter,
  EvaluateJobsSortField,
} from '@nemo/sdk/generated/anonymizer/schema';
import { Banner, Panel } from '@nvidia/foundations-react-core';
import { ANONYMIZER_POLLING_INTERVAL_MS } from '@studio/routes/AnonymizerJobDetailRoute/util';
import { getAnonymizerEvaluateJobRoute } from '@studio/routes/utils';
import { isJobTerminated } from '@studio/util/safeSynthesizer';
import { keepPreviousData } from '@tanstack/react-query';
import { type ComponentProps, type FC, useCallback, useEffect } from 'react';

const EVALUATIONS_PAGE_SIZE = 10;

interface EvaluationsPanelProps {
  readonly workspace: string;
  readonly runJobName: string;
}

export const EvaluationsPanel: FC<EvaluationsPanelProps> = ({ workspace, runJobName }) => {
  const openRow = useRowNavigation();
  const dataViewState = DataView.useDataViewState({
    pagination: { pageSize: EVALUATIONS_PAGE_SIZE },
  });
  const { pageIndex, pageSize } = dataViewState.pagination.state;
  const setPagination = dataViewState.pagination.set;

  const { data, isLoading, error } = useAnonymizerListEvaluateJobs(
    workspace,
    {
      sort: EvaluateJobsSortField['-created_at'],
      page: pageIndex + 1,
      page_size: pageSize,
      filter: jsonFilter<EvaluateJobsListFilter>({ 'spec.request.job': { $eq: runJobName } }),
    },
    {
      query: {
        placeholderData: keepPreviousData,
        refetchInterval: (query) =>
          query.state.data?.data.some((job) => !isJobTerminated(job.status))
            ? ANONYMIZER_POLLING_INTERVAL_MS
            : false,
      },
    }
  );

  const jobs = data?.data ?? [];
  const totalResults = data?.pagination?.total_results ?? 0;
  const pageIsEmpty = !isLoading && !error && jobs.length === 0;
  const lastPageIndex = Math.max(0, Math.ceil(totalResults / pageSize) - 1);

  useEffect(() => {
    if (pageIsEmpty && pageIndex > 0) {
      setPagination((pagination) => ({
        ...pagination,
        pageIndex: Math.min(pagination.pageIndex - 1, lastPageIndex),
      }));
    }
  }, [pageIsEmpty, pageIndex, lastPageIndex, setPagination]);

  const makeColumns = useCallback<
    ComponentProps<typeof StudioDataView<EvaluateJob>>['makeColumns']
  >(
    (col) => [
      col.accessor('name', { header: 'Name' }),
      col.accessor('status', {
        header: 'Status',
        size: 125,
        cell: ({ getValue }) => {
          const status = getValue();
          return status ? <StatusBadge status={status} /> : null;
        },
      }),
      col.accessor('created_at', {
        header: 'Created',
        size: 150,
        cell: ({ getValue }) => {
          const createdAt = getValue();
          return createdAt ? <RelativeTime datetime={createdAt} /> : null;
        },
      }),
    ],
    []
  );

  if (pageIsEmpty && pageIndex === 0) {
    return null;
  }

  return (
    <Panel slotHeading="Evaluations" elevation="high" density="compact">
      {error ? (
        <Banner kind="inline" status="error">
          Could not load evaluations for this job.
        </Banner>
      ) : (
        <StudioDataView<EvaluateJob>
          dataViewState={dataViewState}
          makeColumns={makeColumns}
          onRowClick={(row, _index, event) =>
            openRow(event, getAnonymizerEvaluateJobRoute(workspace, row.name))
          }
          attributes={{
            DataViewRoot: {
              data: jobs,
              totalCount: totalResults,
              requestStatus: isLoading ? 'loading' : undefined,
            },
            DataViewPagination: { showWhileEmpty: false, showWhileLessThanPageSize: false },
          }}
        />
      )}
    </Panel>
  );
};
