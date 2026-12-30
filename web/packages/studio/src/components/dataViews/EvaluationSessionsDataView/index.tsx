// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import {
  type Root as DataViewRoot,
  EditColumnsMenu,
} from '@nemo/common/src/components/DataView/internal';
import { StudioDataView } from '@nemo/common/src/components/DataView/StudioDataView';
import { EntityEmptyState } from '@nemo/common/src/components/EntityEmptyState';
import { StatusBadge } from '@nemo/common/src/components/StatusBadge';
import { useRowLinks } from '@nemo/common/src/hooks/useRowNavigation';
import { useStudioDataViewState } from '@nemo/common/src/hooks/useStudioDataViewState';
import { formatDurationMs } from '@nemo/common/src/utils/date';
import { formatEvaluatorScore, snakeCaseToTitleCase } from '@nemo/common/src/utils/formatters';
import { LayoutColumns } from '@nemo/icons/icons';
import { useGetEvaluation } from '@nemo/sdk/generated/platform/evaluations';
import { getListEvaluatorResultsQueryOptions } from '@nemo/sdk/generated/platform/evaluator-results';
import { useListEvaluationSessions } from '@nemo/sdk/generated/platform/experiments';
import type {
  EvaluationSessionFilter,
  EvaluationSessionResponse,
  ListEvaluationSessionsParams,
} from '@nemo/sdk/generated/platform/schema';
import { Badge, Stack, Text, Tooltip } from '@nvidia/foundations-react-core';
import { listEvaluationSessionsWithModeFallback } from '@studio/components/dataViews/EvaluationSessionsDataView/listEvaluationSessionsWithModeFallback';
import { IntakePayloadPreviewCell } from '@studio/components/IntakeLists/IntakePayloadPreviewCell';
import { useWorkspaceFromPath } from '@studio/hooks/useWorkspaceFromPath';
import { getEvaluationSessionTraceDetailRoute } from '@studio/routes/utils';
import { tooltipClassName } from '@studio/styles/common';
import { formatCost, formatInteger } from '@studio/util/intakeTelemetry';
import { keepPreviousData, useQueries } from '@tanstack/react-query';
import { type ComponentProps, type FC, useMemo, useState } from 'react';

type SessionRow = EvaluationSessionResponse & { _rowId: string };

interface EvaluationSessionsDataViewProps {
  evaluationName: string;
  experimentName: string;
}

const mapStatusForBadge = (status: EvaluationSessionResponse['status']) =>
  status === 'success' ? 'completed' : status;

// Column id → API sort field. All session sort fields are direct 1:1 matches so no
// translation is needed beyond listing the sortable ids.
const SESSION_SORT_FIELD_MAP: Readonly<Record<string, string>> = {
  test_case_name: 'test_case_name',
  latency_ms: 'latency_ms',
  cost_total_usd: 'cost_total_usd',
  status: 'status',
  tokens: 'tokens',
};

// Converts the table's multi-column sorting state to the comma-separated `sort` API param.
// Returns undefined when nothing is sorted so the endpoint uses its default order.
const getSessionSortParam = (sortingState: { id: string; desc: boolean }[]): string | undefined => {
  if (sortingState.length === 0) {
    return undefined;
  }
  const fields = sortingState
    .map(({ id, desc }) => {
      const field = SESSION_SORT_FIELD_MAP[id];
      return field ? `${desc ? '-' : ''}${field}` : undefined;
    })
    .filter((f): f is string => f !== undefined);
  return fields.length > 0 ? fields.join(',') : undefined;
};

interface FailedEvaluatorBadgeProps {
  workspace: string;
  /** The sessions that hold the row's evaluator results, not always the session the row shows. */
  sessionIds: string[];
  evaluator: string;
}

/**
 * The "Failed" marker for an evaluator that ran on this session but produced no score, with the
 * reason the evaluator recorded (its diagnostic, stored as the result's `comment`) on hover. The
 * session row only says *which* evaluators failed; the reason lives on the evaluator result, so it
 * is fetched when the tooltip opens rather than for every cell on the page.
 */
const FailedEvaluatorBadge: FC<FailedEvaluatorBadgeProps> = ({
  workspace,
  sessionIds,
  evaluator,
}) => {
  const [opened, setOpened] = useState(false);
  const queries = useQueries({
    queries: sessionIds.map((sessionId) =>
      getListEvaluatorResultsQueryOptions(
        workspace,
        { filter: { session_id: sessionId, name: evaluator, status: 'FAILED' }, page_size: 10 },
        { query: { enabled: opened } }
      )
    ),
  });
  const isPending = queries.some((query) => query.isPending);
  const results = queries.flatMap((query) => query.data?.data ?? []);
  const reasons = [...new Set(results.map((result) => result.comment).filter(Boolean))];
  return (
    <Tooltip
      side="bottom"
      onOpenChange={(open) => open && setOpened(true)}
      slotContent={
        <Stack gap="density-xs">
          <Text kind="body/semibold/sm">The evaluator ran but produced no score.</Text>
          {!opened || isPending ? (
            <Text kind="body/regular/sm">Loading the reason…</Text>
          ) : reasons.length > 0 ? (
            reasons.map((reason) => (
              <Text key={reason} kind="body/regular/sm">
                {reason}
              </Text>
            ))
          ) : (
            <Text kind="body/regular/sm">No reason was recorded.</Text>
          )}
        </Stack>
      }
    >
      <Badge kind="outline" color="red" className="cursor-default">
        Failed
      </Badge>
    </Tooltip>
  );
};

export const EvaluationSessionsDataView: FC<EvaluationSessionsDataViewProps> = ({
  evaluationName,
  experimentName,
}) => {
  const workspace = useWorkspaceFromPath();
  const rowLinks = useRowLinks((row: SessionRow) =>
    row.trace_id
      ? getEvaluationSessionTraceDetailRoute(
          workspace,
          experimentName,
          evaluationName,
          row.session_id,
          row.trace_id
        )
      : undefined
  );
  const dataViewState = useStudioDataViewState<EvaluationSessionFilter>({
    columnVisibility: {},
    multiSort: true,
  });
  const { data: experiment } = useGetEvaluation(workspace, evaluationName);

  const page = dataViewState.pagination.state.pageIndex + 1;
  const pageSize = dataViewState.pagination.state.pageSize;
  const sessionParams = useMemo<ListEvaluationSessionsParams>(() => {
    const sort = getSessionSortParam(dataViewState.sorting.state);
    return {
      page,
      page_size: pageSize,
      mode: 'preview',
      ...(sort && { sort }),
      filter: {
        ...dataViewState.apiFilter.filter,
        ...(dataViewState.searchBar.state && {
          test_case_name: dataViewState.searchBar.state,
        }),
      },
    };
  }, [
    dataViewState.apiFilter.filter,
    dataViewState.searchBar.state,
    dataViewState.sorting.state,
    page,
    pageSize,
  ]);

  const { data: sessionsResponse, isLoading } = useListEvaluationSessions(
    workspace,
    evaluationName,
    sessionParams,
    {
      query: {
        placeholderData: keepPreviousData,
        queryFn: ({ signal }) =>
          listEvaluationSessionsWithModeFallback(workspace, evaluationName, sessionParams, signal),
      },
    }
  );

  const sessionsData = sessionsResponse?.data;
  const totalCount = sessionsResponse?.pagination?.total_results ?? sessionsData?.length ?? 0;

  const tableData = useMemo<SessionRow[]>(
    () =>
      (sessionsData ?? []).map((session, i) => ({
        ...session,
        _rowId: session.session_id ?? String(i),
      })),
    [sessionsData]
  );

  // Client-side status filter for instant feedback while the debounced API request catches up.
  const immediateStatusFilter = dataViewState.columnFiltering.state.find((f) => f.id === 'status')
    ?.value as string | undefined;
  const visibleTableData = useMemo(
    () =>
      immediateStatusFilter
        ? tableData.filter((row) => row.status === immediateStatusFilter)
        : tableData,
    [tableData, immediateStatusFilter]
  );

  // One column per evaluator. The experiment's `evaluator_names` is the
  // authoritative, stable set across all sessions; we union in any score keys
  // present in the current page's data so a column never goes missing while the
  // experiment is still loading. Sorted for deterministic column ordering.
  const evaluatorNames = useMemo<string[]>(() => {
    const names = new Set<string>(experiment?.evaluator_names ?? []);
    for (const session of sessionsData ?? []) {
      for (const name of Object.keys(session.evaluator_scores ?? {})) {
        names.add(name);
      }
      for (const name of session.failed_evaluators ?? []) {
        names.add(name);
      }
    }
    return Array.from(names).sort();
  }, [experiment?.evaluator_names, sessionsData]);

  const makeColumns: ComponentProps<typeof DataViewRoot<SessionRow>>['makeColumns'] = ({
    accessor,
  }) => [
    accessor('test_case_name', {
      header: 'Test case',
      enableSorting: true,
      size: 200,
      cell: ({ row }) => {
        const value = row.original.test_case_name;
        if (!value) {
          return <Text>-</Text>;
        }
        return (
          <Tooltip slotContent={value} className={tooltipClassName} side="bottom">
            <Text className="cursor-default truncate max-w-[180px] block">{value}</Text>
          </Tooltip>
        );
      },
    }),
    ...evaluatorNames.map((name, index) =>
      accessor((original) => original.evaluator_scores?.[name], {
        id: `score-${index}`,
        header: snakeCaseToTitleCase(name),
        enableSorting: false,
        size: 210,
        meta: { alignment: 'right' },
        cell: ({ row }) => {
          const value = row.original.evaluator_scores?.[name];
          if (value == null && row.original.failed_evaluators?.includes(name)) {
            return (
              <FailedEvaluatorBadge
                workspace={workspace}
                sessionIds={row.original.evaluator_result_session_ids ?? [row.original.session_id]}
                evaluator={name}
              />
            );
          }
          return <Text>{formatEvaluatorScore(value)}</Text>;
        },
      })
    ),
    accessor('status', {
      header: 'Status',
      enableSorting: true,
      meta: {
        filter: {
          type: 'single-select',
          label: 'Status',
          options: [
            { value: 'success', label: 'Completed' },
            { value: 'error', label: 'Error' },
            { value: 'cancelled', label: 'Cancelled' },
            { value: 'unknown', label: 'Unknown' },
          ],
        },
      },
      cell: ({ row }) => <StatusBadge status={mapStatusForBadge(row.original.status)} />,
    }),
    accessor('latency_ms', {
      header: 'Duration',
      enableSorting: true,
      meta: { alignment: 'right' },
      cell: ({ row }) => {
        const ms = row.original.latency_ms;
        return <Text>{ms != null ? formatDurationMs(ms) : '-'}</Text>;
      },
    }),
    accessor('input', {
      header: 'Input',
      enableSorting: false,
      size: 400,
      cell: ({ row }) => <IntakePayloadPreviewCell value={row.original.input} emptyValue="-" />,
    }),
    accessor('output', {
      header: 'Output',
      enableSorting: false,
      size: 400,
      cell: ({ row }) => <IntakePayloadPreviewCell value={row.original.output} emptyValue="-" />,
    }),
    accessor(
      (original) =>
        original.input_tokens != null || original.output_tokens != null
          ? (original.input_tokens ?? 0) + (original.output_tokens ?? 0)
          : undefined,
      {
        id: 'tokens',
        header: 'Tokens',
        enableSorting: true,
        meta: { alignment: 'right' },
        cell: ({ row }) => {
          const { input_tokens, output_tokens } = row.original;
          if (input_tokens == null && output_tokens == null) {
            return <Text>-</Text>;
          }
          return <Text>{formatInteger((input_tokens ?? 0) + (output_tokens ?? 0))}</Text>;
        },
      }
    ),
    accessor('cost_total_usd', {
      header: 'Cost',
      enableSorting: true,
      meta: { alignment: 'right' },
      cell: ({ row }) => <Text>{formatCost(row.original.cost_total_usd)}</Text>,
    }),
  ];

  return (
    <StudioDataView
      dataViewState={dataViewState}
      makeColumns={makeColumns}
      searchField="test_case_name"
      {...rowLinks}
      toolbarSlotEnd={
        <EditColumnsMenu
          kind="secondary"
          showChevron={false}
          slotContent={<div aria-hidden className="h-0 w-[230px]" />}
        >
          <>
            <LayoutColumns />
            <span className="hide-mobile">Columns</span>
          </>
        </EditColumnsMenu>
      }
      attributes={{
        DataViewRoot: {
          data: visibleTableData,
          totalCount,
          requestStatus: isLoading && !sessionsData ? 'loading' : undefined,
        },
        DataViewSearchBar: { placeholder: 'Search case...' },
        DataViewTableContent: {
          renderEmptyState: ({ hasFiltersApplied, hasSearchApplied }) =>
            hasFiltersApplied || hasSearchApplied ? (
              <EntityEmptyState
                entity="evaluationSessions"
                variant="no-results"
                onClearFilters={dataViewState.resetFilters}
              />
            ) : (
              <EntityEmptyState
                entity="evaluationSessions"
                variant="first-use"
                workspace={workspace}
              />
            ),
        },
      }}
    />
  );
};
