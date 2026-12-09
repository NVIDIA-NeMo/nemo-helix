// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { getErrorMessage } from '@nemo/common/src/api/common/utils';
import { withOperators } from '@nemo/common/src/api/filterOperators';
import { CancelConfirmationModal } from '@nemo/common/src/components/CancelConfirmationModal';
import { CANCEL_JOB_DESCRIPTION } from '@nemo/common/src/components/CancelConfirmationModal/constants';
import { dateTimeFilter } from '@nemo/common/src/components/DataView/dateTimeFilter';
import type * as DataView from '@nemo/common/src/components/DataView/internal';
import {
  ROW_ACTIONS_COLUMN_SIZE,
  ROW_SELECTION_COLUMN_SIZE,
  StudioDataView,
} from '@nemo/common/src/components/DataView/StudioDataView';
import { DeleteConfirmationModal } from '@nemo/common/src/components/DeleteConfirmationModal';
import { EntityEmptyState } from '@nemo/common/src/components/EntityEmptyState';
import { ErrorPanel } from '@nemo/common/src/components/ErrorPanel';
import { Link } from '@nemo/common/src/components/PrefetchLink';
import { QuickActionsMenuRoot } from '@nemo/common/src/components/QuickActionsMenu/QuickActionsMenuRoot';
import { RelativeTime } from '@nemo/common/src/components/RelativeTime';
import { ScoreGauge } from '@nemo/common/src/components/ScoreGauge';
import { StatusBadge } from '@nemo/common/src/components/StatusBadge';
import { JOB_POLLING_INTERVAL_MS } from '@nemo/common/src/constants';
import { useAnnounceCancellation } from '@nemo/common/src/hooks/useAnnounceCancellation';
import { useRowNavigation } from '@nemo/common/src/hooks/useRowNavigation';
import { useStudioDataViewState } from '@nemo/common/src/hooks/useStudioDataViewState';
import { getSortParam } from '@nemo/common/src/utils/query';
import { Trash } from '@nemo/icons/icons';
import { useJobsCancelJob, useJobsDeleteJob } from '@nemo/sdk/generated/platform/jobs';
import {
  getSafeSynthesizerDownloadJobResultSummaryQueryOptions as getDownloadJobResultSummaryQueryOptions,
  getSafeSynthesizerListJobsQueryKey,
  useSafeSynthesizerListJobs,
} from '@nemo/sdk/generated/safe-synthesizer/safe-synthesizer';
import type {
  GenerateJob,
  GenerateJobsListFilter,
  GenerateJobsSortField,
} from '@nemo/sdk/generated/safe-synthesizer/schema';
import { Button, Stack } from '@nvidia/foundations-react-core';
import {
  isCancellableJob,
  isDeletableJob,
} from '@studio/components/dataViews/SafeSynthesizerJobsDataView/utils';
import { FilesetFilePreviewLink } from '@studio/components/SafeSynthesizerFilesetPreview/FilesetFilePreviewLink';
import { getDeleteJobsDescription, STATUS_FILTER_OPTIONS } from '@studio/constants/platformJobs';
import { useWorkspaceFromPath } from '@studio/hooks/useWorkspaceFromPath';
import {
  getNewSafeSynthesizerRoute,
  getGenerateJobReportRoute,
  getGenerateJobRoute,
} from '@studio/routes/utils';
import { keepPreviousData, useQueries, useQueryClient } from '@tanstack/react-query';
import { type ComponentProps, type FC, useCallback, useMemo, useState } from 'react';
import { useNavigate } from 'react-router';

type GenerateJobWithId = GenerateJob & { id: string };

export const GenerateJobsDataView: FC = () => {
  const navigate = useNavigate();
  const openRow = useRowNavigation();
  const workspace = useWorkspaceFromPath();
  const queryClient = useQueryClient();

  const dataViewState = useStudioDataViewState({
    defaultSort: [{ id: 'created_at', desc: true }],
  });

  const [deleteJobs, setDeleteJobs] = useState<GenerateJob[]>([]);
  const [cancelTarget, setCancelTarget] = useState<GenerateJob | undefined>(undefined);
  const announceCancellation = useAnnounceCancellation();

  const deleteJobMutation = useJobsDeleteJob({
    mutation: {
      onSuccess: () =>
        queryClient.resetQueries({
          queryKey: getSafeSynthesizerListJobsQueryKey(workspace),
        }),
    },
  });

  const handleDeleteJobs = async () => {
    const invalid = deleteJobs.filter((job) => !job.workspace || !job.name);
    if (invalid.length > 0) {
      throw new Error(
        `Cannot delete ${invalid.length} job${invalid.length !== 1 ? 's' : ''}: missing workspace or name.`
      );
    }
    await Promise.all(
      deleteJobs.map(async (job) => {
        try {
          await deleteJobMutation.mutateAsync({ workspace: job.workspace!, name: job.name });
        } catch (error) {
          throw new Error(
            `Failed to delete job "${job.name}": ${error instanceof Error ? error.message : 'Unknown error'}`
          );
        }
      })
    );
    return true;
  };

  // Cancel job mutation
  const cancelJobMutation = useJobsCancelJob({
    mutation: {
      onSuccess: (job, variables) => {
        announceCancellation(variables.workspace, { name: variables.name, status: job.status });
        queryClient.resetQueries({
          queryKey: getSafeSynthesizerListJobsQueryKey(workspace),
        });
      },
    },
  });

  // Fetch jobs using dataViewState for pagination, sorting, search, and filters
  const {
    data: safeSynthesizerResponse,
    isLoading,
    error,
    refetch,
  } = useSafeSynthesizerListJobs(
    workspace,
    {
      sort: getSortParam(dataViewState.sorting.state) as GenerateJobsSortField,
      page: dataViewState.pagination.state.pageIndex + 1,
      page_size: dataViewState.pagination.state.pageSize,
      filter: {
        ...((dataViewState.apiFilter.filter ?? {}) as GenerateJobsListFilter),
        ...(dataViewState.apiFilter.searchText
          ? withOperators<GenerateJobsListFilter>({
              name: { $like: dataViewState.apiFilter.searchText },
            })
          : {}),
      },
    },
    {
      query: {
        placeholderData: keepPreviousData,
        refetchInterval: (query) =>
          query.state.status === 'error' ? false : JOB_POLLING_INTERVAL_MS,
        refetchOnMount: 'always',
      },
    }
  );

  // Filter jobs with valid IDs for summary queries
  const jobsWithIds = useMemo(
    () =>
      (safeSynthesizerResponse?.data || []).filter(
        (row): row is GenerateJobWithId => row.id !== undefined
      ),
    [safeSynthesizerResponse?.data]
  );

  // Fetch summary data for each row that has completed status
  const summaryQueries = useQueries({
    queries:
      safeSynthesizerResponse?.data
        .filter((row) => row.name !== undefined && row.workspace !== undefined)
        .map((row) =>
          getDownloadJobResultSummaryQueryOptions(row.workspace!, row.name!, {
            query: {
              enabled: row.status === 'completed',
              staleTime: 10 * 60 * 1000, // 10 minutes
              gcTime: 10 * 60 * 1000, // 10 minutes
            },
          })
        ) ?? [],
  });

  // Ensure each job has a unique id for DataView row selection
  const jobs = useMemo<GenerateJobWithId[]>(
    () =>
      (safeSynthesizerResponse?.data || []).map((job) => ({
        ...job,
        id: job.id || `${job.workspace}/${job.name}`,
      })),
    [safeSynthesizerResponse?.data]
  );

  // Create a map of job id to summary query index for efficient lookup
  const summaryDataMap = useMemo(() => {
    const map = new Map<string, number>();
    jobsWithIds.forEach((row, index) => {
      map.set(row.id, index);
    });
    return map;
  }, [jobsWithIds]);

  const hasActiveFilters =
    !!dataViewState.debouncedSearchBar || dataViewState.debouncedColumnFilters.length > 0;

  // Column definitions
  const makeColumns: ComponentProps<typeof StudioDataView<GenerateJobWithId>>['makeColumns'] =
    useCallback(
      ({ accessor }, { rowSelectionColumn, rowActionsColumn }) => [
        rowSelectionColumn({
          size: ROW_SELECTION_COLUMN_SIZE,
        }),
        accessor('name', {
          header: 'Name',
        }),
        {
          id: 'fileset',
          header: 'Dataset',
          cell: ({ row }: { row: DataView.TanstackTable.Row<GenerateJobWithId> }) => (
            <FilesetFilePreviewLink url={row.original.spec?.data_source as string}>
              <span className="truncate font-semibold text-sm">
                {row.original.spec?.data_source as string}
              </span>
            </FilesetFilePreviewLink>
          ),
        },
        {
          id: 'sqs',
          header: () => (
            <abbr title="Synthetic Quality Score" className="no-underline">
              SQS
            </abbr>
          ),
          size: 70,
          cell: ({ row }: { row: DataView.TanstackTable.Row<GenerateJobWithId> }) => {
            const summaryIndex = summaryDataMap.get(row.original.id);
            const summaryData =
              summaryIndex !== undefined ? summaryQueries[summaryIndex]?.data : undefined;
            return (
              <Link
                to={getGenerateJobReportRoute(workspace, row.original.name!)}
                className="flex items-center"
                aria-label={`View SQS for job ${row.original.name}`}
              >
                <ScoreGauge score={summaryData?.synthetic_data_quality_score} size="sm" />
              </Link>
            );
          },
        },
        {
          id: 'dps',
          header: () => (
            <abbr title="Data Privacy Score" className="no-underline">
              DPS
            </abbr>
          ),
          size: 70,
          cell: ({ row }: { row: DataView.TanstackTable.Row<GenerateJobWithId> }) => {
            const summaryIndex = summaryDataMap.get(row.original.id);
            const summaryData =
              summaryIndex !== undefined ? summaryQueries[summaryIndex]?.data : undefined;
            return (
              <Link
                to={getGenerateJobReportRoute(workspace, row.original.name!)}
                className="flex items-center"
                aria-label={`View DPS for job ${row.original.name}`}
              >
                <ScoreGauge score={summaryData?.data_privacy_score} size="sm" />
              </Link>
            );
          },
        },
        accessor('created_at', {
          id: 'created_at',
          header: 'Created',
          enableSorting: true,
          size: 150,
          meta: {
            filter: dateTimeFilter('Created At'),
          },
          cell: ({ row }) =>
            row.original.created_at ? <RelativeTime datetime={row.original.created_at} /> : null,
        }),
        accessor('status', {
          header: 'Status',
          size: 125,
          meta: {
            filter: {
              type: 'single-select' as const,
              label: 'Status',
              options: STATUS_FILTER_OPTIONS,
            },
          },
          cell: ({ row }) =>
            row.original.status ? <StatusBadge status={row.original.status} /> : null,
        }),
        rowActionsColumn({
          size: ROW_ACTIONS_COLUMN_SIZE,
          enableResizing: false,
          cell: ({ row }) => (
            <QuickActionsMenuRoot
              actions={[
                {
                  label: 'View Summary',
                  onSelect: () => {
                    if (row.original.name) {
                      navigate(getGenerateJobRoute(workspace, row.original.name));
                    }
                  },
                },
                ...(row.original.status === 'completed'
                  ? [
                      {
                        label: 'View Report',
                        onSelect: () => {
                          if (row.original.name) {
                            navigate(getGenerateJobReportRoute(workspace, row.original.name));
                          }
                        },
                      },
                    ]
                  : []),
              ]}
              cancelAction={
                isCancellableJob(row.original.status)
                  ? { onSelect: () => setCancelTarget(row.original) }
                  : undefined
              }
              deleteAction={
                isDeletableJob(row.original.status)
                  ? { onSelect: () => setDeleteJobs([row.original]) }
                  : undefined
              }
            />
          ),
        }),
      ],
      [navigate, summaryDataMap, summaryQueries, workspace]
    );

  const totalResults = safeSynthesizerResponse?.pagination?.total_results ?? 0;

  return (
    <Stack className="flex-1 min-h-0">
      <StudioDataView<GenerateJobWithId>
        dataViewState={dataViewState}
        searchField="name"
        makeColumns={makeColumns}
        onRowClick={(row: GenerateJobWithId, _index, event) => {
          if (row.name) {
            openRow(event, getGenerateJobRoute(workspace, row.name));
          }
        }}
        renderBulkActions={({ selectedRows }) => (
          <Button
            kind="tertiary"
            aria-label="Delete selected jobs"
            onClick={() => setDeleteJobs(selectedRows)}
          >
            <Trash /> Delete
          </Button>
        )}
        attributes={{
          DataViewSearchBar: {
            placeholder: 'Search Jobs...',
          },
          DataViewRoot: {
            data: jobs,
            totalCount: totalResults,
            requestStatus: error
              ? 'error'
              : isLoading && !safeSynthesizerResponse
                ? 'loading'
                : undefined,
          },
          DataViewTableContent: {
            renderErrorState: () => (
              <ErrorPanel
                errorMessage={
                  getErrorMessage(error ?? new Error()) || 'Failed to load Safe Synthesizer jobs'
                }
                attributes={{
                  ErrorMessage: {
                    slotFooter: (
                      <Button kind="secondary" onClick={() => refetch()}>
                        Retry
                      </Button>
                    ),
                  },
                }}
              />
            ),
            renderEmptyState: () =>
              hasActiveFilters ? (
                <EntityEmptyState
                  entity="safeSynthesizerJobs"
                  variant="no-results"
                  onClearFilters={dataViewState.resetFilters}
                />
              ) : (
                <EntityEmptyState
                  entity="safeSynthesizerJobs"
                  variant="first-use"
                  onCreate={() => navigate(getNewSafeSynthesizerRoute(workspace))}
                />
              ),
          },
        }}
      />

      {deleteJobs.length > 0 && (
        <DeleteConfirmationModal
          open
          entity="Safe Synthesizer job"
          ids={deleteJobs.map((job) => job.name)}
          description={getDeleteJobsDescription(deleteJobs.length)}
          onDelete={handleDeleteJobs}
          onClose={() => {
            setDeleteJobs([]);
            dataViewState.rowSelection.set({});
          }}
        />
      )}

      {cancelTarget && (
        <CancelConfirmationModal
          open
          entity="Safe Synthesizer job"
          id={cancelTarget.name ?? ''}
          description={CANCEL_JOB_DESCRIPTION}
          onClose={() => setCancelTarget(undefined)}
          onCancel={async () => {
            if (cancelTarget.workspace && cancelTarget.name) {
              await cancelJobMutation.mutateAsync({
                workspace: cancelTarget.workspace,
                name: cancelTarget.name,
              });
            }
          }}
        />
      )}
    </Stack>
  );
};
