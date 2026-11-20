// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import {
  ROW_SELECTION_COLUMN_SIZE,
  StudioDataView,
} from '@nemo/common/src/components/DataView/StudioDataView';
import { DeleteConfirmationModal } from '@nemo/common/src/components/DeleteConfirmationModal';
import { ElapsedTime } from '@nemo/common/src/components/ElapsedTime';
import { EntityEmptyState } from '@nemo/common/src/components/EntityEmptyState';
import { getDataViewEmptyStateVariant } from '@nemo/common/src/components/EntityEmptyState/getDataViewEmptyStateVariant';
import { Link } from '@nemo/common/src/components/PrefetchLink';
import { QuickActionsMenuRoot } from '@nemo/common/src/components/QuickActionsMenu/QuickActionsMenuRoot';
import { RelativeTime } from '@nemo/common/src/components/RelativeTime';
import { StatusBadge } from '@nemo/common/src/components/StatusBadge';
import { HelixJobTerminalStatuses } from '@nemo/common/src/constants/query';
import { useRowNavigation } from '@nemo/common/src/hooks/useRowNavigation';
import { useStudioDataViewState } from '@nemo/common/src/hooks/useStudioDataViewState';
import { utcToLocalDate } from '@nemo/common/src/utils/date';
import { Trash } from '@nemo/icons/icons';
import {
  deleteEvaluation,
  getListEvaluationsQueryKey,
} from '@nemo/sdk/generated/platform/evaluations';
import { Button, Flex, Stack, Text, Tooltip } from '@nvidia/foundations-react-core';
import { type EvalJobRow, evalDurationMs, evalJobDetailRoute } from '@studio/api/evaluation/utils';
import { invalidateSessionDeletion } from '@studio/api/intake/invalidateSessionDeletion';
import { EvalRunOutcomeBadge } from '@studio/components/evaluation/EvalRunOutcomeBanner';
import { evaluationFilesetName } from '@studio/components/evaluation/experimentEvalConfig';
import {
  type EvaluatorScore,
  evaluatorScores,
} from '@studio/routes/agents/AgentDetailRoute/evaluations/formatRollups';
import {
  type AgentEvaluationRow,
  primaryExperimentName,
} from '@studio/routes/agents/AgentDetailRoute/useAgentDetails';
import {
  getAgentRunEvaluationRoute,
  getEvaluationDetailRoute,
  getExperimentDetailRoute,
  getWorkspaceJobDetailRoute,
} from '@studio/routes/utils';
import { useQueryClient } from '@tanstack/react-query';
import { type ComponentProps, type FC, useCallback, useMemo, useState } from 'react';
import { useNavigate } from 'react-router';

interface AgentEvalTableRow {
  id: string;
  evaluation: AgentEvaluationRow | null;
  job: EvalJobRow | null;
}

const isTerminalJob = (job: EvalJobRow): boolean =>
  HelixJobTerminalStatuses.some((status) => status === job.status);

const timestampMs = (value?: string): number => {
  const time = utcToLocalDate(value)?.getTime();
  return time != null && Number.isFinite(time) ? time : 0;
};

const createdAtMs = (row: AgentEvalTableRow): number =>
  timestampMs(row.job?.created_at ?? row.evaluation?.created_at);

// A run that never publishes (no `publication.intake`) has no evaluation record, so its job
// stands in for the name, test case count and token spend.
const rowName = ({ evaluation, job }: AgentEvalTableRow): string | undefined =>
  evaluation?.name ?? job?.evaluationName ?? job?.name;

const testCaseCount = ({ evaluation, job }: AgentEvalTableRow): number | undefined =>
  evaluation?.test_case_count ?? job?.outcome?.total;

const totalTokens = ({ evaluation, job }: AgentEvalTableRow): number | undefined =>
  evaluation?.tokens?.sum ?? job?.totalTokens;

const meanTokens = ({ evaluation, job }: AgentEvalTableRow): number | undefined => {
  if (evaluation?.tokens?.mean != null) {
    return evaluation.tokens.mean;
  }
  const cases = job?.outcome?.total;
  return job?.totalTokens != null && cases ? job.totalTokens / cases : undefined;
};

const preferredJob = (a: EvalJobRow, b: EvalJobRow): EvalJobRow => {
  if (isTerminalJob(a) !== isTerminalJob(b)) {
    return isTerminalJob(a) ? b : a;
  }
  return timestampMs(b.created_at) >= timestampMs(a.created_at) ? b : a;
};

const mergeRows = (evaluations: AgentEvaluationRow[], jobs: EvalJobRow[]): AgentEvalTableRow[] => {
  const jobByEvaluation: Record<string, EvalJobRow> = {};
  for (const job of jobs) {
    if (!job.evaluationName) {
      continue;
    }
    const claimed = jobByEvaluation[job.evaluationName];
    jobByEvaluation[job.evaluationName] = claimed ? preferredJob(claimed, job) : job;
  }

  const published = new Set(evaluations.map((evaluation) => evaluation.name));
  const rows: AgentEvalTableRow[] = evaluations.map((evaluation) => ({
    id: `eval:${evaluation.name}`,
    evaluation,
    job: jobByEvaluation[evaluation.name] ?? null,
  }));
  for (const job of jobs) {
    if (job.evaluationName && published.has(job.evaluationName)) {
      continue;
    }
    rows.push({ id: `job:${job.id}`, evaluation: null, job });
  }

  return rows.sort((a, b) => createdAtMs(b) - createdAtMs(a));
};

/** A row has room for two lines of chips. Two evaluators fit as they are; past that, the first
 *  chip takes one line and the "+N more" chip the other, so nothing is clipped. */
const visibleScoreChips = (count: number): number => (count <= 2 ? count : 1);

/** One evaluator's mean for a run, with how many of its attempts failed to score. */
const ScoreChip: FC<{ score: EvaluatorScore }> = ({ score }) => (
  <Flex
    gap="density-xxs"
    align="baseline"
    className="whitespace-nowrap rounded bg-surface-raised px-1.5 py-0.5"
  >
    <Text className="text-secondary" kind="body/regular/sm">
      {score.label}
    </Text>
    <Text kind="body/semibold/sm">{score.value}</Text>
    {score.failedCount > 0 && (
      <Text
        kind="body/regular/sm"
        color="danger"
        title={`${score.failedCount} of the attempts failed to score and count as 0`}
      >
        ({score.failedCount} failed)
      </Text>
    )}
  </Flex>
);

interface EvaluationsTableProps {
  workspace: string;
  /** The agent these evaluations belong to, seeded into a re-run started from a row. */
  agentName?: string;
  evaluations: AgentEvaluationRow[];
  /** All evaluator jobs for the agent (any status). Supplies the status, live duration and job link
   *  for a published evaluation, and stands in as a whole row for a run that has yet to publish. */
  jobs: EvalJobRow[];
}

/** Every evaluation for the agent, ungrouped, from the moment its run is submitted. */
export const EvaluationsTable: FC<EvaluationsTableProps> = ({
  workspace,
  agentName,
  evaluations,
  jobs,
}) => {
  const navigate = useNavigate();
  const openRow = useRowNavigation();
  const queryClient = useQueryClient();
  const dataViewState = useStudioDataViewState();
  const [deleteRows, setDeleteRows] = useState<AgentEvaluationRow[]>([]);
  // The evaluation a "New evaluation from this configuration" click is re-running, or null when
  // the form is closed.
  const rows = useMemo(() => mergeRows(evaluations, jobs), [evaluations, jobs]);
  // StudioDataView is `dataMode="manual"`, so it renders exactly the rows it is handed and leaves
  // paging to the caller. Both source lists are already in memory, so slice here rather than
  // refetching a page.
  const { pageIndex, pageSize } = dataViewState.pagination.state;
  const pageRows = useMemo(
    () => rows.slice(pageIndex * pageSize, pageIndex * pageSize + pageSize),
    [rows, pageIndex, pageSize]
  );

  const handleDelete = useCallback(
    async (rowsToDelete: AgentEvaluationRow[]) => {
      const results = await Promise.allSettled(
        rowsToDelete.map((row) => deleteEvaluation(workspace, row.name))
      );
      await queryClient.invalidateQueries({ queryKey: getListEvaluationsQueryKey(workspace) });
      await invalidateSessionDeletion(queryClient, workspace);

      const failed = rowsToDelete.filter((_, index) => results[index]?.status === 'rejected');
      if (failed.length) {
        setDeleteRows(failed);
        throw new Error(
          `${failed.length} of ${rowsToDelete.length} evaluation${rowsToDelete.length !== 1 ? 's' : ''} could not be deleted. Retry to attempt only those.`
        );
      }
    },
    [workspace, queryClient]
  );

  // The evaluation's own results when there is one; its route is nested under an experiment, so a
  // row whose experiment has not resolved has nowhere to go. A run with no evaluation opens the
  // job's results instead.
  const destinationFor = useCallback(
    (row: AgentEvalTableRow): string | undefined => {
      if (row.evaluation) {
        const experimentName = primaryExperimentName(row.evaluation);
        return experimentName
          ? getEvaluationDetailRoute(workspace, experimentName, row.evaluation.name)
          : undefined;
      }
      return row.job ? evalJobDetailRoute(workspace, row.job) : undefined;
    },
    [workspace]
  );

  const makeColumns: ComponentProps<typeof StudioDataView<AgentEvalTableRow>>['makeColumns'] =
    useCallback(
      ({ accessor }, { rowSelectionColumn, rowActionsColumn }) => [
        rowSelectionColumn({ size: ROW_SELECTION_COLUMN_SIZE }),
        accessor(rowName, {
          id: 'name',
          header: 'Evaluation',
          cell: ({ row }) => {
            const name = rowName(row.original);
            return <Text title={name}>{name ?? '—'}</Text>;
          },
        }),
        accessor((row) => (row.evaluation ? primaryExperimentName(row.evaluation) : undefined), {
          id: 'experiment',
          header: 'Experiment',
          size: 200,
          cell: ({ row }) => {
            const { evaluation } = row.original;
            const name = evaluation ? primaryExperimentName(evaluation) : undefined;
            if (!name) {
              return <Text>—</Text>;
            }
            return (
              <Link
                to={getExperimentDetailRoute(workspace, name)}
                title={name}
                className="text-primary underline"
                // Inside a clickable row, don't let the click also open the row.
                onClick={(event) => event.stopPropagation()}
              >
                {name}
              </Link>
            );
          },
        }),
        accessor((row) => row.job?.status ?? (row.evaluation ? 'completed' : undefined), {
          id: 'status',
          header: 'Status',
          cell: ({ row }) => {
            const { job, evaluation } = row.original;
            if (job) {
              return (
                <Flex align="center" gap="density-xs" className="flex-wrap">
                  <StatusBadge status={job.status} />
                  <EvalRunOutcomeBadge outcome={job.outcome} />
                </Flex>
              );
            }
            return evaluation ? <StatusBadge status="completed" /> : <Text>—</Text>;
          },
        }),
        accessor(testCaseCount, {
          id: 'test_case_count',
          header: 'Test Cases',
          size: 100,
          cell: ({ row }) => {
            const count = testCaseCount(row.original);
            return <Text>{count ? count : '—'}</Text>;
          },
        }),
        accessor((row) => row.evaluation?.aggregate_scores, {
          id: 'aggregate_scores',
          header: 'Scores',
          size: 220,
          enableSorting: false,
          cell: ({ row }) => {
            const { evaluation } = row.original;
            const scores = evaluation ? evaluatorScores(evaluation) : [];
            if (scores.length === 0) {
              return <Text>—</Text>;
            }
            // The cell is a fixed height, so past a couple of chips the rest would be clipped
            // without a trace. Fold the remainder into one chip whose tooltip lists them; the
            // full comparison lives on the experiment page.
            const visible = visibleScoreChips(scores.length);
            const shown = scores.slice(0, visible);
            const folded = scores.slice(visible);
            return (
              <Flex gap="density-xs" className="flex-wrap">
                {shown.map((score) => (
                  <ScoreChip key={score.key} score={score} />
                ))}
                {folded.length > 0 && (
                  <Tooltip
                    side="bottom"
                    slotContent={
                      <Stack gap="density-xs">
                        {folded.map((score) => (
                          <Text key={score.key} kind="body/regular/sm">
                            {score.label} {score.value}
                            {score.failedCount > 0 ? ` (${score.failedCount} failed)` : ''}
                          </Text>
                        ))}
                      </Stack>
                    }
                  >
                    <Text
                      kind="body/semibold/sm"
                      className="cursor-default whitespace-nowrap rounded bg-surface-raised px-1.5 py-0.5"
                      data-testid="more-scores"
                    >
                      +{folded.length} more
                      {folded.some((score) => score.failedCount > 0) && (
                        <Text kind="body/regular/sm" color="danger">
                          {' '}
                          ({folded.reduce((sum, score) => sum + score.failedCount, 0)} failed)
                        </Text>
                      )}
                    </Text>
                  </Tooltip>
                )}
              </Flex>
            );
          },
        }),
        accessor(meanTokens, {
          id: 'tokens',
          header: 'Avg Tokens',
          enableSorting: false,
          cell: ({ row }) => {
            const mean = meanTokens(row.original);
            return <Text>{mean != null ? Math.round(mean).toLocaleString() : '—'}</Text>;
          },
        }),
        accessor(totalTokens, {
          id: 'total_tokens',
          header: 'Total Tokens',
          enableSorting: false,
          cell: ({ row }) => {
            const sum = totalTokens(row.original);
            return <Text>{sum != null ? Math.round(sum).toLocaleString() : '—'}</Text>;
          },
        }),
        accessor((row) => evalDurationMs(row.evaluation?.metadata), {
          id: 'duration',
          header: 'Duration',
          enableSorting: false,
          // The evaluation's recorded duration first; else the job's own start → last update.
          cell: ({ row }) => {
            const { job, evaluation } = row.original;
            return (
              <ElapsedTime
                start={job?.created_at}
                end={job?.updated_at}
                durationMs={evalDurationMs(evaluation?.metadata)}
                running={job != null && !isTerminalJob(job)}
              />
            );
          },
        }),
        accessor(createdAtMs, {
          id: 'created_at',
          header: 'Created',
          cell: ({ row }) => {
            const datetime = row.original.job?.created_at ?? row.original.evaluation?.created_at;
            return datetime ? <RelativeTime datetime={datetime} /> : '—';
          },
        }),
        accessor((row) => row.job?.name, {
          id: 'job',
          header: 'Job',
          cell: ({ row }) => {
            const { job } = row.original;
            if (!job) {
              return <Text>—</Text>;
            }
            return (
              <Link
                to={getWorkspaceJobDetailRoute(workspace, job.name)}
                className="text-primary underline"
                title={job.name}
              >
                {job.name}
              </Link>
            );
          },
        }),
        rowActionsColumn({
          cell: ({ row: { original: row } }) => {
            const { evaluation, job } = row;
            const rerunAgent = agentName ?? evaluation?.agent_names?.[0];
            const actions = [
              // Only offered for a row that carries a reusable eval config; without one the form
              // would open on an evaluation it has to reject.
              ...(evaluation && evaluationFilesetName(evaluation) && rerunAgent
                ? [
                    {
                      label: 'New evaluation from this configuration',
                      onSelect: () =>
                        navigate(
                          getAgentRunEvaluationRoute(workspace, rerunAgent, evaluation.name)
                        ),
                    },
                  ]
                : []),
              ...(job
                ? [
                    {
                      label: 'View job',
                      onSelect: () => navigate(getWorkspaceJobDetailRoute(workspace, job.name)),
                    },
                  ]
                : []),
            ];
            return actions.length > 0 ? <QuickActionsMenuRoot actions={actions} /> : null;
          },
        }),
      ],
      [agentName, navigate, workspace]
    );

  return (
    <>
      <StudioDataView<AgentEvalTableRow>
        dataViewState={dataViewState}
        makeColumns={makeColumns}
        onRowClick={(row, _index, event) => {
          const destination = destinationFor(row);
          if (destination) {
            openRow(event, destination);
          }
        }}
        renderBulkActions={({ selectedRows }) => (
          <Button
            kind="tertiary"
            aria-label="Delete selected evaluations"
            onClick={() =>
              setDeleteRows(selectedRows.flatMap((row) => (row.evaluation ? [row.evaluation] : [])))
            }
          >
            <Trash /> Delete
          </Button>
        )}
        attributes={{
          DataViewRoot: {
            data: pageRows,
            totalCount: rows.length,
            reactTableOptions: {
              enableRowSelection: (row) => row.original.evaluation != null,
            },
          },
          DataViewTableContent: {
            renderEmptyState: (state) => (
              <EntityEmptyState
                entity="agentEvaluations"
                workspace={workspace}
                {...getDataViewEmptyStateVariant(state, dataViewState.resetFilters)}
              />
            ),
          },
        }}
      />

      {deleteRows.length > 0 && (
        <DeleteConfirmationModal
          open
          entity="evaluation"
          ids={deleteRows.map((row) => row.name)}
          description="The selected evaluations and eligible complete sessions, including all their current traces and spans, are deleted. Sessions shared with live or unresolved evaluations are preserved. Requires intake.sessions.delete (workspace Admin by default). Annotations and evaluator results are retained. Later ingestion can recreate telemetry. This cannot be undone."
          onDelete={async () => {
            await handleDelete(deleteRows);
            return true;
          }}
          onClose={() => {
            setDeleteRows([]);
            dataViewState.rowSelection.set({});
          }}
        />
      )}
    </>
  );
};
