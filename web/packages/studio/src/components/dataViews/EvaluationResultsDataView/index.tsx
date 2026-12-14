// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { getErrorMessage } from '@nemo/common/src/api/common/utils';
import { type FilterTree, jsonFilter } from '@nemo/common/src/api/filterOperators';
import { CancelJobButton } from '@nemo/common/src/components/CancelJobButton';
import { dateTimeFilter } from '@nemo/common/src/components/DataView/dateTimeFilter';
import { StudioDataView } from '@nemo/common/src/components/DataView/StudioDataView';
import { EntityEmptyState } from '@nemo/common/src/components/EntityEmptyState';
import { ErrorPanel } from '@nemo/common/src/components/ErrorPanel';
import { RelativeTime } from '@nemo/common/src/components/RelativeTime';
import { StatusBadge } from '@nemo/common/src/components/StatusBadge';
import { JOB_POLLING_INTERVAL_MS } from '@nemo/common/src/constants';
import { useRowNavigation } from '@nemo/common/src/hooks/useRowNavigation';
import {
  type ApiFilter,
  useStudioDataViewState,
} from '@nemo/common/src/hooks/useStudioDataViewState';
import type { toInferenceModelName } from '@nemo/common/src/utils/models';
import { getSortParamWithWhitelist } from '@nemo/common/src/utils/query';
import {
  getEvalsListEvaluateJobsQueryKey,
  useEvalsListEvaluateJobs,
} from '@nemo/sdk/generated/evals/evals-plugin-jobs-routes';
import type { EvaluateJob, EvaluateJobsListFilter } from '@nemo/sdk/generated/evals/schema';
import { EvaluateJobsSortField } from '@nemo/sdk/generated/evals/schema/EvaluateJobsSortField';
import { useListEvaluations } from '@nemo/sdk/generated/platform/evaluations';
import { useListExperiments } from '@nemo/sdk/generated/platform/experiments';
import { Flex, Text } from '@nvidia/foundations-react-core';
import { evalRunOutcomeOf } from '@studio/api/evaluation/runOutcome';
import { useJobExperiments } from '@studio/api/evaluation/useJobExperiments';
import { EvalRunOutcomeBadge } from '@studio/components/evaluation/EvalRunOutcomeBanner';
import { ExperimentLinks } from '@studio/components/evaluation/ExperimentLinks';
import { DEFAULT_LARGE_PAGE_SIZE } from '@studio/constants/constants';
import { STATUS_FILTER_OPTIONS } from '@studio/constants/platformJobs';
import { useWorkspaceFromPath } from '@studio/hooks/useWorkspaceFromPath';
import { getEvaluationResultDetailsRoute } from '@studio/routes/utils';
import { keepPreviousData, useQueryClient } from '@tanstack/react-query';
import { type ComponentProps, useEffect, useState } from 'react';

const STATUS_OPTIONS_WITH_ALL = [{ value: '', label: 'All' }, ...STATUS_FILTER_OPTIONS];

// The most evaluations of one experiment used to filter runs. Their names travel in a single `$in`
// query parameter on the jobs request, so this stays small enough to keep the URL within the
// length limits of proxies and servers.
const MAX_EXPERIMENT_EVALUATIONS = 200;

/**
 * The list's filter state: the job list filter plus the `experiment` column filter. A job has no
 * experiment field, so `experiment` (an Experiment id) never reaches the jobs API as-is --
 * {@link buildFilter} turns it into a match on the evaluations that experiment holds.
 */
type EvaluationResultsFilter = EvaluateJobsListFilter & { experiment?: string };

/** Ties a job to the Intake evaluation it published under, and through it to its Experiment. */
// Jobs submitted before `evaluation_id` was renamed still carry the old key in their stored spec,
// so a published-evaluation filter has to match either.
const PUBLISHED_EVALUATION_FIELD = 'spec.publication.intake.evaluation_name';
const LEGACY_PUBLISHED_EVALUATION_FIELD = 'spec.publication.intake.evaluation_id';

/** Experiment cell: links to the Experiment(s) the run belongs to, or a dash for a run with none. */
const ExperimentCell = ({ workspace, job }: { workspace: string; job: EvaluateJob }) => {
  const experiments = useJobExperiments(workspace, job);
  return experiments.length > 0 ? (
    <ExperimentLinks workspace={workspace} experiments={experiments} maxVisible={1} />
  ) : (
    <Text kind="body/regular/sm">—</Text>
  );
};

const SORTABLE_FIELDS = Object.values(EvaluateJobsSortField).filter((v) => !v.startsWith('-'));
const DEFAULT_SORT = EvaluateJobsSortField['-created_at'];

const AGENT_TARGET_FORMATS = ['generic', 'nemo_agent_toolkit'];

// `$nin` alone drops runs whose spec names no target, so the null branch keeps those.
const NOT_AGENT_TRIGGERED: FilterTree<EvaluateJobsListFilter> = {
  $or: [
    { 'spec.target.format': { $nin: AGENT_TARGET_FORMATS } },
    { 'spec.target.format': { $eq: null } },
  ],
};

const buildFilter = (
  apiFilter: ApiFilter<EvaluationResultsFilter>,
  targetModelName?: string,
  experimentEvaluationNames?: string[]
): EvaluateJobsListFilter => {
  const conditions: FilterTree<EvaluateJobsListFilter>[] = [NOT_AGENT_TRIGGERED];
  // `spec.target.name` is the name the run put on the wire: a model's own name,
  // or an adapter's `base&adapters/{workspace}/{adapter}` composite. Callers
  // build it with `toInferenceModelName`, the same helper the submit path uses.
  if (targetModelName) {
    conditions.push({ 'spec.target.name': { $eq: targetModelName } });
  }
  if (experimentEvaluationNames?.length) {
    conditions.push({
      $or: [
        { [PUBLISHED_EVALUATION_FIELD]: { $in: experimentEvaluationNames } },
        { [LEGACY_PUBLISHED_EVALUATION_FIELD]: { $in: experimentEvaluationNames } },
      ],
    });
  }
  // `experiment` is handled above (via the evaluation names); it is not a jobs-API field.
  const jobFilterEntries = Object.entries(apiFilter.filter ?? {}).filter(
    ([key]) => key !== 'experiment'
  );
  if (jobFilterEntries.length > 0) {
    conditions.push(Object.fromEntries(jobFilterEntries));
  }
  if (apiFilter.searchText) {
    conditions.push({ name: { $like: apiFilter.searchText } });
  }
  return jsonFilter<EvaluateJobsListFilter>(
    conditions.length === 1 ? conditions[0] : { $and: conditions }
  );
};

export interface EvaluationResultsDataViewProps {
  /**
   * Narrows the list to runs that evaluated this model or adapter, named as
   * `spec.target.name` stores it -- see {@link toInferenceModelName}. Omitted
   * lists every model evaluation in the workspace.
   */
  targetModelName?: string;
  /**
   * Create action offered by the first-use empty state. Omitted renders the
   * state without one, which is what the workspace-wide list does today.
   */
  onCreate?: () => void;
}

export const EvaluationResultsDataView = ({
  targetModelName,
  onCreate,
}: EvaluationResultsDataViewProps = {}) => {
  const workspace = useWorkspaceFromPath();
  const openRow = useRowNavigation();
  const queryClient = useQueryClient();

  const dataViewState = useStudioDataViewState<EvaluationResultsFilter>({
    defaultSort: [{ id: 'created_at', desc: true }],
  });

  // Options for the Experiment filter.
  const { data: experimentsPage } = useListExperiments(
    workspace,
    { page_size: DEFAULT_LARGE_PAGE_SIZE },
    { query: { enabled: !!workspace } }
  );
  const experimentOptions = [
    { value: '', label: 'All' },
    ...(experimentsPage?.data ?? []).map((experiment) => ({
      value: experiment.id,
      label: experiment.name,
    })),
  ];

  // A job only reaches an Experiment through the evaluation it published to, so filtering by
  // Experiment means: list that Experiment's evaluations, then match jobs published under them.
  const experimentId = dataViewState.apiFilter.filter?.experiment;
  const { data: experimentEvaluations, error: experimentEvaluationsError } = useListEvaluations(
    workspace,
    { filter: { experiment_id: experimentId }, page_size: MAX_EXPERIMENT_EVALUATIONS },
    { query: { enabled: !!workspace && !!experimentId } }
  );
  const experimentEvaluationNames = experimentId
    ? experimentEvaluations?.data.map((evaluation) => evaluation.name)
    : undefined;
  // More evaluations than the cap means the names are only part of the experiment's membership, so
  // filtering jobs by them would silently drop runs. Report the limit instead of a partial list.
  const experimentTooLarge =
    !!experimentId &&
    (experimentEvaluations?.pagination?.total_results ?? 0) >
      (experimentEvaluations?.data.length ?? 0);
  const experimentLimitError = experimentTooLarge
    ? new Error(
        `This experiment has more than ${MAX_EXPERIMENT_EVALUATIONS} evaluations, which is too many to filter runs by.`
      )
    : undefined;
  const experimentLookupError = experimentEvaluationsError ?? experimentLimitError;
  // Wait for the names before querying jobs, so an unfiltered list never flashes in; and with no
  // evaluations to match there are no jobs, which is an empty result rather than an `$in: []`.
  // A failed lookup stops the wait and surfaces as the list's error instead of loading forever.
  const awaitingExperimentNames =
    !!experimentId && experimentEvaluationNames === undefined && !experimentLookupError;
  const experimentHasNoRuns = experimentEvaluationNames?.length === 0;
  const jobsQueryLive = !awaitingExperimentNames && !experimentHasNoRuns && !experimentLookupError;

  const {
    data: jobsData,
    isLoading,
    isPlaceholderData,
    error: jobsError,
  } = useEvalsListEvaluateJobs(
    workspace,
    {
      page: dataViewState.pagination.state.pageIndex + 1,
      page_size: dataViewState.pagination.state.pageSize,
      sort: getSortParamWithWhitelist(dataViewState.sorting.state, SORTABLE_FIELDS, DEFAULT_SORT),
      filter: buildFilter(dataViewState.apiFilter, targetModelName, experimentEvaluationNames),
    },
    {
      query: {
        enabled: jobsQueryLive,
        placeholderData: keepPreviousData,
        staleTime: 0,
        refetchOnWindowFocus: true,
        // Job rows change state on their own, so the list has to poll -- as
        // every sibling job list does. Without it a status badge is frozen at
        // whatever it was on page load, and Cancel appears to hang at
        // "Cancelling" even after the job has long since finished.
        refetchInterval: JOB_POLLING_INTERVAL_MS,
      },
    }
  );

  // `keepPreviousData` holds the last page while a new query loads, which is right for paging and
  // sorting but wrong when the Experiment changes: those rows belong to the previous filter. While
  // the names load, the jobs query key even equals the cached unfiltered one, so "not placeholder"
  // alone does not mean the rows fit the chosen Experiment. Track the Experiment the rows on screen
  // were fetched for, advancing only when the jobs query is live for the current one and has landed.
  // Starts unset, not at the selected Experiment: on a mount with one selected, rows cached for the
  // unfiltered list must stay hidden until the filtered query has landed.
  const [settledExperimentId, setSettledExperimentId] = useState<string | undefined>(undefined);
  useEffect(() => {
    if (jobsQueryLive && !isPlaceholderData) {
      setSettledExperimentId(experimentId);
    }
  }, [jobsQueryLive, isPlaceholderData, experimentId]);
  // Not for the cases with their own rows-free state: no runs to show, or a lookup error.
  const showingStaleExperiment =
    settledExperimentId !== experimentId && !experimentHasNoRuns && !experimentLookupError;

  const error = experimentLookupError ?? jobsError;
  const jobs =
    experimentHasNoRuns || experimentLookupError || showingStaleExperiment
      ? []
      : (jobsData?.data ?? []);

  const makeColumns: ComponentProps<typeof StudioDataView<EvaluateJob>>['makeColumns'] = ({
    accessor,
  }) => [
    accessor((original) => original?.name || '', {
      id: 'name',
      header: 'Name',
    }),
    accessor((original) => original?.status || '', {
      id: 'status',
      header: 'Status',
      size: 160,
      meta: {
        filter: {
          type: 'single-select' as const,
          label: 'Status',
          options: STATUS_OPTIONS_WITH_ALL,
        },
      },
      cell: ({ row }) => (
        <Flex align="center" gap="density-xs" className="flex-wrap">
          <StatusBadge status={row.original.status} />
          <EvalRunOutcomeBadge outcome={evalRunOutcomeOf(row.original.status_details)} />
        </Flex>
      ),
    }),
    accessor(() => '', {
      id: 'experiment',
      header: 'Experiment',
      enableSorting: false,
      meta: {
        filter: {
          type: 'single-select' as const,
          label: 'Experiment',
          options: experimentOptions,
        },
      },
      cell: ({ row }) => <ExperimentCell workspace={workspace} job={row.original} />,
    }),
    accessor((original) => original?.created_at || '', {
      id: 'created_at',
      header: 'Created',
      size: 200,
      enableSorting: true,
      meta: {
        filter: dateTimeFilter('Created At'),
      },
      cell: ({ row }) => <RelativeTime datetime={row.original.created_at ?? ''} />,
    }),
    accessor(() => '', {
      id: 'actions',
      header: '',
      enableSorting: false,
      cell: ({ row }) => (
        <Flex justify="end">
          <CancelJobButton
            workspace={workspace}
            jobName={row.original.name}
            jobStatus={row.original.status}
            onCancelled={() =>
              queryClient.invalidateQueries({
                queryKey: getEvalsListEvaluateJobsQueryKey(workspace),
              })
            }
            compact
          />
        </Flex>
      ),
    }),
  ];

  const hasActiveFilters =
    !!dataViewState.debouncedSearchBar || dataViewState.debouncedColumnFilters.length > 0;
  const isInitialEmpty = jobs.length === 0 && !isLoading && !error && !hasActiveFilters;

  // A failed experiment lookup is reported inside the table so its filter stays reachable and can
  // be cleared; only a failed jobs request replaces the whole view.
  if (jobsError && !experimentLookupError) {
    return <ErrorPanel errorMessage={getErrorMessage(jobsError)} />;
  }

  return (
    <StudioDataView<EvaluateJob>
      dataViewState={dataViewState}
      searchField="name"
      makeColumns={makeColumns}
      onRowClick={(row, _index, event) => {
        if (!row.name) {
          return;
        }
        openRow(event, getEvaluationResultDetailsRoute(workspace, row.name));
      }}
      attributes={{
        DataViewSearchBar: {
          placeholder: 'Search by name',
        },
        DataViewRoot: {
          data: jobs,
          totalCount: experimentHasNoRuns ? 0 : (jobsData?.pagination?.total_results ?? 0),
          // `isLoading`, not `isFetching`: this list polls, and `isFetching` is
          // true on every background refetch, which swapped the rows for
          // skeletons every few seconds. `keepPreviousData` was already holding
          // the rows -- the table was simply being told they were not there.
          requestStatus:
            awaitingExperimentNames || showingStaleExperiment || (isLoading && !jobsData)
              ? 'loading'
              : undefined,
        },
        DataViewTableContent: {
          renderEmptyState: () =>
            experimentLookupError ? (
              <ErrorPanel errorMessage={getErrorMessage(experimentLookupError)} />
            ) : isInitialEmpty ? (
              <EntityEmptyState
                entity="evaluationResults"
                variant="first-use"
                onCreate={onCreate}
              />
            ) : (
              <EntityEmptyState
                entity="evaluationResults"
                variant="no-results"
                onClearFilters={dataViewState.resetFilters}
              />
            ),
        },
      }}
    />
  );
};
