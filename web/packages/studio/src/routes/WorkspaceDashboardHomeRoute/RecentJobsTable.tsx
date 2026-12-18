// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { getErrorMessage } from '@nemo/common/src/api/common/utils';
import { StudioDataView } from '@nemo/common/src/components/DataView/StudioDataView';
import { ElapsedTime } from '@nemo/common/src/components/ElapsedTime';
import { EntityEmptyState } from '@nemo/common/src/components/EntityEmptyState';
import { ErrorPanel } from '@nemo/common/src/components/ErrorPanel';
import { StatusBadge } from '@nemo/common/src/components/StatusBadge';
import { useRowLinks } from '@nemo/common/src/hooks/useRowNavigation';
import { useStudioDataViewState } from '@nemo/common/src/hooks/useStudioDataViewState';
import type { HelixJobResponse } from '@nemo/sdk/generated/platform/schema';
import { getSourceTitle } from '@studio/components/dataViews/JobsDataView/sourceDisplay';
import { SourceTag } from '@studio/components/dataViews/JobsDataView/SourceTag';
import { getJobDetailRoute } from '@studio/components/dataViews/JobsDataView/utils';
import { CUSTOMIZER_ENABLED } from '@studio/constants/environment';
import { useWorkspaceFromPath } from '@studio/hooks/useWorkspaceFromPath';
import { getNewCustomizationJobRoute } from '@studio/routes/utils';
import { isJobRunning } from '@studio/routes/WorkspaceDashboardHomeRoute/recentJobsUtils';
import { useRecentJobs } from '@studio/routes/WorkspaceDashboardHomeRoute/useRecentJobs';
import type { ComponentProps } from 'react';
import { useNavigate } from 'react-router';

// Module-level so cells don't remount on every poll.
const makeColumns: ComponentProps<typeof StudioDataView<HelixJobResponse>>['makeColumns'] = ({
  accessor,
}) => [
  accessor((original) => original?.name || '', {
    id: 'name',
    header: 'Name',
  }),
  accessor((original) => original?.source || '', {
    id: 'source',
    header: 'Source',
    meta: {
      title: (cell) => getSourceTitle(cell.getValue()),
    },
    cell: ({ row }) => {
      const sourceValue = row.original.source;
      if (!sourceValue) {
        return '-';
      }
      return <SourceTag source={sourceValue} readOnly />;
    },
  }),
  accessor((original) => original?.status || '', {
    id: 'status',
    header: 'Status',
    cell: ({ row }) => <StatusBadge status={row.original.status} />,
  }),
  accessor((original) => original?.created_at || '', {
    id: 'elapsed',
    header: 'Elapsed time',
    meta: { title: false },
    cell: ({ row }) => (
      <ElapsedTime
        start={row.original.created_at}
        end={row.original.updated_at}
        running={isJobRunning(row.original.status)}
      />
    ),
  }),
];

export const RecentJobsTable = () => {
  const workspace = useWorkspaceFromPath();
  const navigate = useNavigate();
  const rowLinks = useRowLinks((row: HelixJobResponse) => getJobDetailRoute(row, workspace));

  const dataViewState = useStudioDataViewState({
    defaultPageSize: 10,
  });
  const { pageRows, totalCount, isLoading, error } = useRecentJobs(workspace, dataViewState);

  return (
    <StudioDataView<HelixJobResponse>
      dataViewState={dataViewState}
      makeColumns={makeColumns}
      {...rowLinks}
      attributes={{
        DataViewRoot: {
          data: pageRows,
          totalCount,
          requestStatus: error ? 'error' : isLoading ? 'loading' : undefined,
        },
        DataViewPagination: { showWhileError: totalCount > 0 },
        DataViewTableContent: {
          renderErrorState: () => (
            <ErrorPanel errorMessage={error ? getErrorMessage(error) : undefined} />
          ),
          renderEmptyState: () => (
            <EntityEmptyState
              entity="recentJobs"
              className="py-density-xl"
              variant="first-use"
              onCreate={
                CUSTOMIZER_ENABLED
                  ? () => navigate(getNewCustomizationJobRoute(workspace))
                  : undefined
              }
            />
          ),
        },
      }}
    />
  );
};
