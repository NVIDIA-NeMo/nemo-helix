// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { AccessibleTitle } from '@nemo/common/src/components/AccessibleTitle';
import { AccordionPanel } from '@nemo/common/src/components/AccordionPanel';
import { CancelConfirmationModal } from '@nemo/common/src/components/CancelConfirmationModal';
import { DownloadMenu } from '@nemo/common/src/components/DownloadMenu';
import {
  DOWNLOAD_FORMATS,
  useDownloadPayload,
} from '@nemo/common/src/components/DownloadMenu/useDownloadPayload';
import { ErrorMessage } from '@nemo/common/src/components/ErrorMessage';
import { KVPair } from '@nemo/common/src/components/KVPair';
import { Link } from '@nemo/common/src/components/PrefetchLink';
import { RelativeTime } from '@nemo/common/src/components/RelativeTime';
import { StatusBadge } from '@nemo/common/src/components/StatusBadge';
import { useLiveSeconds } from '@nemo/common/src/hooks/useLiveSeconds';
import { useToast } from '@nemo/common/src/providers/toast/useToast';
import { formatDurationMs, formatTimeInSeconds, utcToLocalDate } from '@nemo/common/src/utils/date';
import { CloseCircle, IconClipboard, Beaker, IconDocument } from '@nemo/icons/icons';
import { evalsCancelAgentEvaluateJob } from '@nemo/sdk/generated/evals/evals-plugin-agent-eval-jobs-routes';
import { useGetEvaluation } from '@nemo/sdk/generated/platform/evaluations';
import type { HelixJobStatus } from '@nemo/sdk/generated/platform/schema';
import {
  Block,
  Button,
  Flex,
  Badge,
  Grid,
  PageHeader,
  Panel,
  Spinner,
  Stack,
  Text,
} from '@nvidia/foundations-react-core';
import {
  aggregateScoresOf,
  agentNameForJob,
  evalConfigName,
  fetchAgentEvalBundle,
  fetchAgentEvalJob,
  fetchAgentEvalResult,
  joinBundleByTask,
  joinBundleByTrial,
  parseBundleRef,
  taskCountForJob,
} from '@studio/api/evaluation/agent-evaluations';
import { evalRunOutcomeOf } from '@studio/api/evaluation/runOutcome';
import { evalDurationMs, intakeEvaluationName } from '@studio/api/evaluation/utils';
import { usePageCommands } from '@studio/components/CommandPalette/pageCommands';
import { AgentEvalTaskResultsPanel } from '@studio/components/evaluation/AgentEvalTaskResultsPanel';
import { EvalAggregateScoresTable } from '@studio/components/evaluation/EvalAggregateScoresTable';
import { EvalMetricCoverageTable } from '@studio/components/evaluation/EvalMetricCoverageTable';
import { EvalRunOutcomeBanner } from '@studio/components/evaluation/EvalRunOutcomeBanner';
import { JobBackendLinks } from '@studio/components/evaluation/Jobs/JobBackendLinks';
import { StatusLogsContent } from '@studio/components/evaluation/Jobs/StatusLogsContent';
import { ROUTE_PARAMS } from '@studio/constants/routes';
import { useWorkspaceFromPath } from '@studio/hooks/useWorkspaceFromPath';
import { useBreadcrumbs } from '@studio/providers/breadcrumbs/useBreadcrumbs';
import {
  getAgentEvaluationsTabRoute,
  getAgentsListRoute,
  getFilesetRoute,
} from '@studio/routes/utils';
import { useRequiredPathParams } from '@studio/util/hooks/useRequiredPathParams';
import { formatCost } from '@studio/util/intakeTelemetry';
import { agentEvalExport } from '@studio/util/resultExports';
import { useQuery, useQueryClient } from '@tanstack/react-query';
import { type FC, useEffect, useState } from 'react';

const TERMINAL_STATUSES = new Set([
  'completed',
  'succeeded',
  'success',
  'failed',
  'cancelled',
  'canceled',
  'error',
]);

const isTerminal = (status: string | undefined): boolean =>
  TERMINAL_STATUSES.has((status ?? '').toLowerCase());

export const AgentEvaluationDetailRoute: FC = () => {
  const workspace = useWorkspaceFromPath();
  const { agentEvalJobName: jobName } = useRequiredPathParams([ROUTE_PARAMS.agentEvalJobName]);
  const toast = useToast();
  const queryClient = useQueryClient();

  // Job + status — refetched while the job is non-terminal so the badge stays
  // live without forcing a page reload.
  const { data: job, isLoading: isLoadingJob } = useQuery({
    queryKey: ['agent-eval-job', workspace, jobName] as const,
    queryFn: ({ signal }) => fetchAgentEvalJob(workspace, jobName, signal),
    enabled: !!workspace && !!jobName,
    refetchInterval: (query) => (isTerminal(query.state.data?.status) ? false : 5_000),
  });

  // The "Evaluations" crumb links the agent's eval tab, but the agent name only arrives with
  // the loaded job — so set breadcrumbs from an effect keyed on it (the useBreadcrumbs `items`
  // param runs once on mount and would keep the crumb non-clickable after the job resolves).
  const agentName = job ? agentNameForJob(job) : null;
  const { setBreadcrumbs } = useBreadcrumbs();
  useEffect(() => {
    setBreadcrumbs([
      { slotLabel: 'Agents', href: getAgentsListRoute(workspace) },
      agentName
        ? {
            slotLabel: 'Evaluations',
            href: getAgentEvaluationsTabRoute(workspace, agentName),
            preserveQuery: true,
          }
        : { slotLabel: 'Evaluations' },
      { slotLabel: jobName },
    ]);
    return () => setBreadcrumbs([]);
  }, [setBreadcrumbs, workspace, agentName, jobName]);

  const isJobTerminal = isTerminal(job?.status);
  const canCancelJob = !!job?.status && !isJobTerminal;
  const [cancelModalOpen, setCancelModalOpen] = useState(false);
  const liveSeconds = useLiveSeconds({
    startDate: !isJobTerminal ? utcToLocalDate(job?.created_at) : undefined,
  });

  // How long the run took, once it finished. The job row itself cannot answer this — it is written
  // at create and on rerun, never on a status change — so the duration comes from the evaluation the
  // run published under. Fetched by name, so it lands as soon as the publish does.
  const publishedEvaluation = intakeEvaluationName(job?.spec.publication?.intake);
  const { data: evaluation } = useGetEvaluation(workspace, publishedEvaluation ?? '', {
    query: { enabled: !!workspace && !!publishedEvaluation && isJobTerminal },
  });
  const durationMs = evalDurationMs(evaluation?.metadata);

  const handleCancelJob = async () => {
    if (!jobName) {
      return;
    }
    await evalsCancelAgentEvaluateJob(workspace, jobName);
    toast.success('Job cancelled');
    void queryClient.invalidateQueries({ queryKey: ['agent-eval-job', workspace, jobName] });
  };

  // Aggregate scores (mean/min/max per metric) from the queryable result record.
  // Only meaningful once the job is terminal. The record is persisted best-effort and
  // may lag the terminal status, so poll while it is still absent and stop once it loads.
  const { data: result, isLoading: isLoadingResult } = useQuery({
    queryKey: ['agent-eval-result', workspace, jobName] as const,
    queryFn: ({ signal }) => fetchAgentEvalResult(workspace, jobName, signal),
    enabled: !!workspace && !!jobName && isJobTerminal,
    refetchInterval: (query) => (query.state.data == null ? 5_000 : false),
  });

  // Per-task detail (agent response + per-task score + diagnostics) from the
  // result bundle referenced by the record. Gated on the result being loaded; polls
  // while the bundle is still absent so late-written artifacts are picked up.
  const { data: bundle, isLoading: isLoadingBundle } = useQuery({
    queryKey: ['agent-eval-bundle', workspace, jobName, result?.bundle_ref] as const,
    queryFn: ({ signal }) => fetchAgentEvalBundle(workspace, result?.bundle_ref, signal),
    enabled: !!workspace && isJobTerminal && !!result?.bundle_ref,
    refetchInterval: (query) => (query.state.data == null ? 5_000 : false),
  });

  const allScores = aggregateScoresOf(result ?? null);
  const taskDetails = joinBundleByTask(bundle ?? null);
  const downloadFileName = `${jobName}-results`;
  const downloadDisabled =
    !isJobTerminal ||
    isLoadingResult ||
    // A referenced bundle that has not loaded yet (still polling, or 404 so far) would
    // otherwise export the aggregate scores in place of the per-trial rows.
    (!!result?.bundle_ref && !bundle) ||
    (allScores.length === 0 && taskDetails.length === 0);
  const { download, isDownloading } = useDownloadPayload();

  usePageCommands([
    ...DOWNLOAD_FORMATS.map(({ format, label }) => ({
      id: `evaluation.download-${format}`,
      title: `Download results as ${label}`,
      keywords: ['export', 'results', format],
      enabled: !!job && !downloadDisabled && !isDownloading,
      perform: () => {
        if (job) {
          void download(
            () => agentEvalExport(job, result, allScores, joinBundleByTrial(bundle ?? null)),
            downloadFileName,
            format
          );
        }
      },
    })),
    {
      id: 'evaluation.cancel',
      title: 'Cancel job',
      keywords: ['stop', 'abort', 'evaluation'],
      enabled: canCancelJob,
      perform: () => setCancelModalOpen(true),
    },
  ]);

  if (isLoadingJob && !job) {
    return (
      <Flex align="center" justify="center" className="h-full w-full">
        <Spinner size="medium" aria-label="Loading evaluation..." />
      </Flex>
    );
  }

  if (!job) {
    return (
      <Stack padding="density-2xl">
        <ErrorMessage
          header="Evaluation not found"
          message={`No evaluation job named "${jobName}" in workspace "${workspace}".`}
        />
      </Stack>
    );
  }

  const statusMessage =
    typeof job.status_details?.message === 'string' ? job.status_details.message : null;
  const errorMessage =
    typeof job.error_details?.message === 'string' ? job.error_details.message : null;
  // The outcome banner already explains a failed run, so the backend's exit-code message would only
  // repeat it with less information.
  const responseMessage = evalRunOutcomeOf(job.status_details)?.failed
    ? null
    : (errorMessage ?? statusMessage);
  const nativeScores = allScores.filter((s) => !s.name.startsWith('runner.'));
  const runnerScores = allScores.filter((s) => s.name.startsWith('runner.'));
  const artifactsFileset = result?.bundle_ref
    ? (parseBundleRef(result.bundle_ref)?.fileset ?? null)
    : null;

  return (
    <AccessibleTitle title={`Evaluation - ${jobName}`}>
      <Stack className="w-full p-density-2xl min-h-full" gap="density-2xl">
        <PageHeader
          slotHeading={
            <Flex align="center" gap="2">
              {jobName}
              <Badge kind="outline" color="gray">
                Task-Driven
              </Badge>
            </Flex>
          }
          slotDescription="Agent evaluation via nemo-evals. Scores aggregate per metric across the evaluated tasks."
          slotActions={
            <DownloadMenu
              fileName={downloadFileName}
              disabled={downloadDisabled}
              getData={() =>
                agentEvalExport(job, result, allScores, joinBundleByTrial(bundle ?? null))
              }
            />
          }
        />

        <Grid cols={{ base: 1, xl: 2 }} gap="density-2xl">
          <Panel
            elevation="high"
            density="compact"
            slotHeading={
              <Flex align="center" justify="between" className="w-full">
                <Flex align="center" gap="2">
                  <IconClipboard />
                  Details
                </Flex>
                {canCancelJob && (
                  <Button
                    kind="tertiary"
                    color="danger"
                    size="small"
                    onClick={() => setCancelModalOpen(true)}
                  >
                    <CloseCircle /> Cancel Job
                  </Button>
                )}
              </Flex>
            }
          >
            <Stack gap="density-xl">
              <EvalRunOutcomeBanner statusDetails={job.status_details} />
              <KVPair label="Name" value={job.name} loading={isLoadingJob} />
              <KVPair
                label="Status"
                value={
                  <Flex align="center" gap="density-md">
                    <StatusBadge status={job.status} />
                    {!isJobTerminal && liveSeconds !== undefined && (
                      <Text kind="body/regular/sm">{formatTimeInSeconds(liveSeconds)}</Text>
                    )}
                    {isJobTerminal && durationMs !== undefined && (
                      <Text kind="body/regular/sm">{formatDurationMs(durationMs)}</Text>
                    )}
                  </Flex>
                }
                loading={isLoadingJob}
              />
              <JobBackendLinks
                workspace={workspace}
                jobId={job.id}
                currentAttempt={job.attempt_id}
                status={job.status}
              />
              <KVPair label="Agent" value={agentNameForJob(job) ?? '-'} loading={isLoadingJob} />
              <KVPair label="Cost" value={formatCost(evaluation?.cost_usd?.sum)} />
              <KVPair
                label="Tasks"
                value={String(taskCountForJob(job) ?? '-')}
                loading={isLoadingJob}
              />
              {evalConfigName(job) && (
                <KVPair
                  label="Eval Config"
                  value={
                    <Link
                      to={getFilesetRoute(workspace, evalConfigName(job) ?? '')}
                      className="text-primary underline"
                    >
                      {evalConfigName(job)}
                    </Link>
                  }
                />
              )}
              <KVPair
                label="Created"
                value={job.created_at ? <RelativeTime datetime={job.created_at} /> : ''}
                loading={isLoadingJob}
              />
              {artifactsFileset && (
                <KVPair
                  label="Artifacts"
                  value={
                    <Link
                      to={getFilesetRoute(workspace, artifactsFileset)}
                      className="text-primary underline"
                    >
                      View files
                    </Link>
                  }
                />
              )}
              {responseMessage && (
                <KVPair
                  label="Response"
                  value={
                    <Text kind="body/regular/sm" color={errorMessage ? 'danger' : 'default'}>
                      {responseMessage}
                    </Text>
                  }
                />
              )}
            </Stack>
          </Panel>

          <Panel slotHeading="Scores" slotIcon={<Beaker />} elevation="high" density="compact">
            {!isJobTerminal && (
              <Block className="text-subtle">
                Scores are computed once the job reaches a terminal state.
              </Block>
            )}
            {isJobTerminal && isLoadingResult && (
              <Flex justify="center" align="center" className="min-h-[120px] w-full">
                <Spinner size="small" aria-label="Loading scores..." />
              </Flex>
            )}
            {isJobTerminal && !isLoadingResult && (
              <Stack gap="density-lg">
                <EvalAggregateScoresTable
                  scores={[
                    ...nativeScores.filter((s) => s.name.startsWith('view.')),
                    ...nativeScores.filter((s) => !s.name.startsWith('view.')),
                  ]}
                  emptyMessage={
                    runnerScores.length > 0
                      ? 'No native scores recorded for this evaluation.'
                      : undefined
                  }
                />
                {runnerScores.length > 0 && (
                  <Stack gap="density-sm">
                    <Text kind="body/semibold/md">Runner Scores</Text>
                    <EvalAggregateScoresTable scores={runnerScores} disableScoreColoring />
                  </Stack>
                )}
                {result?.summary && <EvalMetricCoverageTable summary={result.summary} />}
              </Stack>
            )}
          </Panel>
        </Grid>

        {isJobTerminal && isLoadingBundle && (
          <Flex justify="center" align="center" className="min-h-[120px] w-full">
            <Spinner size="small" aria-label="Loading task results..." />
          </Flex>
        )}

        {isJobTerminal && !isLoadingBundle && taskDetails.length > 0 && (
          <AgentEvalTaskResultsPanel tasks={taskDetails} />
        )}

        <AccordionPanel slotHeading="Logs" slotIcon={<IconDocument />}>
          <StatusLogsContent
            workspace={workspace}
            jobName={jobName}
            jobStatus={job.status as HelixJobStatus}
          />
        </AccordionPanel>
      </Stack>

      {cancelModalOpen && (
        <CancelConfirmationModal
          open
          entity="evaluation job"
          id={jobName}
          description="Cancelling stops this evaluation. Partial results are not retained."
          onCancel={handleCancelJob}
          onClose={() => setCancelModalOpen(false)}
        />
      )}
    </AccessibleTitle>
  );
};
