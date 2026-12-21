// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { AccessibleTitle } from '@nemo/common/src/components/AccessibleTitle';
import { KVPair } from '@nemo/common/src/components/KVPair';
import { LogViewer } from '@nemo/common/src/components/LogViewer';
import { logStatusForJob } from '@nemo/common/src/utils/logs';
import {
  anonymizerDownloadRunJobResult,
  useAnonymizerGetRunJob,
  useAnonymizerGetRunJobLogs,
  useAnonymizerListRunJobResults,
} from '@nemo/sdk/generated/anonymizer/anonymizer';
import { HelixJobStatus } from '@nemo/sdk/generated/anonymizer/schema/HelixJobStatus';
import { Banner, Grid, PageHeader, Panel, Stack } from '@nvidia/foundations-react-core';
import { AnonymizerJobActionsMenu } from '@studio/components/AnonymizerJobActionsMenu';
import { EMPTY_FIELD_VALUE } from '@studio/constants/constants';
import { ANONYMIZER_ENABLED } from '@studio/constants/environment';
import { ROUTE_PARAMS } from '@studio/constants/routes';
import { useWorkspaceFromPath } from '@studio/hooks/useWorkspaceFromPath';
import { useBreadcrumbs } from '@studio/providers/breadcrumbs/useBreadcrumbs';
import { EvaluationsPanel } from '@studio/routes/AnonymizerJobDetailRoute/components/EvaluationsPanel';
import { FailedRecordsPanel } from '@studio/routes/AnonymizerJobDetailRoute/components/FailedRecordsPanel';
import { JobSummaryPanel } from '@studio/routes/AnonymizerJobDetailRoute/components/JobSummaryPanel';
import { ResultsPanel } from '@studio/routes/AnonymizerJobDetailRoute/components/ResultsPanel';
import { ResultsPreviewPanel } from '@studio/routes/AnonymizerJobDetailRoute/components/ResultsPreviewPanel';
import { RewriteMetricsPanel } from '@studio/routes/AnonymizerJobDetailRoute/components/RewriteMetricsPanel';
import {
  ANONYMIZER_POLLING_INTERVAL_MS,
  isRewriteJob,
  jobSource,
  jobStrategy,
} from '@studio/routes/AnonymizerJobDetailRoute/util';
import { getWorkspaceAnonymizerRoute } from '@studio/routes/utils';
import { useRequiredPathParams } from '@studio/util/hooks/useRequiredPathParams';
import { isJobTerminated } from '@studio/util/safeSynthesizer';
import type { FC } from 'react';
import { useNavigate } from 'react-router';

export const AnonymizerJobDetailRoute: FC | null = ANONYMIZER_ENABLED
  ? () => {
      const workspace = useWorkspaceFromPath();
      const navigate = useNavigate();
      const { anonymizerJobName } = useRequiredPathParams([ROUTE_PARAMS.anonymizerJobName]);

      const {
        data: job,
        isLoading: isLoadingJob,
        error,
      } = useAnonymizerGetRunJob(workspace, anonymizerJobName, {
        query: {
          refetchInterval: (query) =>
            isJobTerminated(query.state.data?.status) ? false : ANONYMIZER_POLLING_INTERVAL_MS,
        },
      });

      const isTerminal = isJobTerminated(job?.status);

      const {
        data: results,
        isLoading: isLoadingResults,
        error: resultsError,
      } = useAnonymizerListRunJobResults(workspace, anonymizerJobName, undefined, {
        query: { enabled: isTerminal },
      });

      const {
        data: logs,
        isLoading: isLoadingLogs,
        error: logsError,
      } = useAnonymizerGetRunJobLogs(workspace, anonymizerJobName, undefined, {
        query: { refetchInterval: isTerminal ? false : ANONYMIZER_POLLING_INTERVAL_MS },
      });

      const artifactUrl = results?.data?.[0]?.artifact_url;
      const isRewrite = job ? isRewriteJob(job) : false;

      useBreadcrumbs({
        items: [
          { href: getWorkspaceAnonymizerRoute(workspace), slotLabel: 'Anonymizer' },
          { slotLabel: anonymizerJobName },
        ],
      });

      return (
        <AccessibleTitle title={`Anonymizer Job - ${anonymizerJobName}`}>
          <Stack className="h-full w-full overflow-auto" gap="density-2xl" padding="density-2xl">
            <PageHeader
              className="p-0"
              slotHeading={anonymizerJobName}
              slotActions={
                job ? (
                  <AnonymizerJobActionsMenu
                    job={job}
                    includeRunEvaluation
                    pageCommands
                    onDeleted={() => navigate(getWorkspaceAnonymizerRoute(workspace))}
                  />
                ) : null
              }
            />

            {error ? (
              <Banner kind="inline" status="error">
                Could not load this job.
              </Banner>
            ) : (
              <Stack gap="density-2xl" className="w-full min-w-0">
                <Grid cols={{ base: 1, xl: 2 }} gap="density-2xl">
                  {job && !isLoadingJob ? (
                    <JobSummaryPanel
                      heading="Job Details"
                      job={job}
                      slotFields={
                        <KVPair label="Strategy" value={jobStrategy(job) ?? EMPTY_FIELD_VALUE} />
                      }
                    >
                      <KVPair label="Source" value={jobSource(job) ?? EMPTY_FIELD_VALUE} />
                    </JobSummaryPanel>
                  ) : null}
                  <ResultsPanel
                    workspace={workspace}
                    jobName={anonymizerJobName}
                    results={results?.data ?? []}
                    isLoading={isLoadingResults}
                    isTerminal={isTerminal}
                    loadError={!!resultsError}
                    downloadResult={anonymizerDownloadRunJobResult}
                  />
                </Grid>
                {job?.status === HelixJobStatus.completed ? (
                  <EvaluationsPanel workspace={workspace} runJobName={anonymizerJobName} />
                ) : null}
                {isTerminal && artifactUrl ? (
                  <>
                    {isRewrite ? (
                      <RewriteMetricsPanel workspace={workspace} artifactUrl={artifactUrl} />
                    ) : null}
                    <ResultsPreviewPanel
                      workspace={workspace}
                      artifactUrl={artifactUrl}
                      isRewrite={isRewrite}
                    />
                    <FailedRecordsPanel workspace={workspace} artifactUrl={artifactUrl} />
                  </>
                ) : null}

                <Panel slotHeading="Logs" elevation="high" density="compact">
                  {logsError ? (
                    <Banner kind="inline" status="error">
                      Could not load logs for this job.
                    </Banner>
                  ) : (
                    <LogViewer
                      logs={logs?.data ?? []}
                      isLoading={isLoadingLogs}
                      logStatus={logStatusForJob(job?.status)}
                      downloadFilename={`anonymizer-${anonymizerJobName}-logs.txt`}
                    />
                  )}
                </Panel>
              </Stack>
            )}
          </Stack>
        </AccessibleTitle>
      );
    }
  : null;
