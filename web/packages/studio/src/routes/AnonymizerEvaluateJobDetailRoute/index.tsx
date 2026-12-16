// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { AccessibleTitle } from '@nemo/common/src/components/AccessibleTitle';
import { KVPair } from '@nemo/common/src/components/KVPair';
import { LogViewer } from '@nemo/common/src/components/LogViewer';
import { Link } from '@nemo/common/src/components/PrefetchLink';
import { logStatusForJob } from '@nemo/common/src/utils/logs';
import {
  anonymizerDownloadEvaluateJobResult,
  useAnonymizerGetEvaluateJob,
  useAnonymizerGetEvaluateJobLogs,
  useAnonymizerListEvaluateJobResults,
} from '@nemo/sdk/generated/anonymizer/anonymizer';
import { Anchor, Banner, Grid, PageHeader, Panel, Stack } from '@nvidia/foundations-react-core';
import { AnonymizerEvaluateJobActionsMenu } from '@studio/components/AnonymizerEvaluateJobActionsMenu';
import { ANONYMIZER_ENABLED } from '@studio/constants/environment';
import { ROUTE_PARAMS } from '@studio/constants/routes';
import { useWorkspaceFromPath } from '@studio/hooks/useWorkspaceFromPath';
import { useBreadcrumbs } from '@studio/providers/breadcrumbs/useBreadcrumbs';
import { FailedRecordsPanel } from '@studio/routes/AnonymizerJobDetailRoute/components/FailedRecordsPanel';
import { JobSummaryPanel } from '@studio/routes/AnonymizerJobDetailRoute/components/JobSummaryPanel';
import { ResultsPanel } from '@studio/routes/AnonymizerJobDetailRoute/components/ResultsPanel';
import { ResultsPreviewPanel } from '@studio/routes/AnonymizerJobDetailRoute/components/ResultsPreviewPanel';
import { ANONYMIZER_POLLING_INTERVAL_MS } from '@studio/routes/AnonymizerJobDetailRoute/util';
import { getAnonymizerJobRoute, getWorkspaceAnonymizerRoute } from '@studio/routes/utils';
import { useRequiredPathParams } from '@studio/util/hooks/useRequiredPathParams';
import { isJobTerminated } from '@studio/util/safeSynthesizer';
import { type FC, useEffect } from 'react';
import { useNavigate } from 'react-router';

export const AnonymizerEvaluateJobDetailRoute: FC | null = ANONYMIZER_ENABLED
  ? () => {
      const workspace = useWorkspaceFromPath();
      const navigate = useNavigate();
      const { anonymizerEvaluateJobName } = useRequiredPathParams([
        ROUTE_PARAMS.anonymizerEvaluateJobName,
      ]);

      const {
        data: job,
        isLoading: isLoadingJob,
        error,
      } = useAnonymizerGetEvaluateJob(workspace, anonymizerEvaluateJobName, {
        query: {
          refetchInterval: (query) =>
            isJobTerminated(query.state.data?.status) ? false : ANONYMIZER_POLLING_INTERVAL_MS,
        },
      });

      const isTerminal = isJobTerminated(job?.status);
      const runJobName = job?.spec.request.job;

      const {
        data: results,
        isLoading: isLoadingResults,
        error: resultsError,
      } = useAnonymizerListEvaluateJobResults(workspace, anonymizerEvaluateJobName, undefined, {
        query: { enabled: isTerminal },
      });

      const {
        data: logs,
        isLoading: isLoadingLogs,
        error: logsError,
      } = useAnonymizerGetEvaluateJobLogs(workspace, anonymizerEvaluateJobName, undefined, {
        query: { refetchInterval: isTerminal ? false : ANONYMIZER_POLLING_INTERVAL_MS },
      });

      const artifactUrl = results?.data?.[0]?.artifact_url;

      const { setBreadcrumbs } = useBreadcrumbs();
      useEffect(() => {
        setBreadcrumbs([
          { href: getWorkspaceAnonymizerRoute(workspace), slotLabel: 'Anonymizer' },
          ...(runJobName
            ? [{ href: getAnonymizerJobRoute(workspace, runJobName), slotLabel: runJobName }]
            : []),
          { slotLabel: anonymizerEvaluateJobName },
        ]);
        return () => setBreadcrumbs([]);
      }, [setBreadcrumbs, workspace, runJobName, anonymizerEvaluateJobName]);

      return (
        <AccessibleTitle title={`Anonymizer Evaluation - ${anonymizerEvaluateJobName}`}>
          <Stack className="h-full w-full overflow-auto" gap="density-2xl" padding="density-2xl">
            <PageHeader
              className="p-0"
              slotHeading={anonymizerEvaluateJobName}
              slotActions={
                job ? (
                  <AnonymizerEvaluateJobActionsMenu
                    job={job}
                    onDeleted={() =>
                      navigate(
                        runJobName
                          ? getAnonymizerJobRoute(workspace, runJobName)
                          : getWorkspaceAnonymizerRoute(workspace)
                      )
                    }
                  />
                ) : null
              }
            />

            {error ? (
              <Banner kind="inline" status="error">
                Could not load this evaluation.
              </Banner>
            ) : (
              <Stack gap="density-2xl" className="w-full min-w-0">
                <Grid cols={{ base: 1, xl: 2 }} gap="density-2xl">
                  {job && !isLoadingJob ? (
                    <JobSummaryPanel
                      heading="Evaluation Details"
                      job={job}
                      slotFields={
                        <KVPair
                          label="Anonymizer job"
                          value={
                            <Anchor asChild>
                              <Link to={getAnonymizerJobRoute(workspace, job.spec.request.job)}>
                                {job.spec.request.job}
                              </Link>
                            </Anchor>
                          }
                        />
                      }
                    />
                  ) : null}
                  <ResultsPanel
                    workspace={workspace}
                    jobName={anonymizerEvaluateJobName}
                    results={results?.data ?? []}
                    isLoading={isLoadingResults}
                    isTerminal={isTerminal}
                    loadError={!!resultsError}
                    downloadResult={anonymizerDownloadEvaluateJobResult}
                  />
                </Grid>
                {isTerminal && artifactUrl ? (
                  <>
                    <ResultsPreviewPanel workspace={workspace} artifactUrl={artifactUrl} />
                    <FailedRecordsPanel workspace={workspace} artifactUrl={artifactUrl} />
                  </>
                ) : null}

                <Panel slotHeading="Logs" elevation="high" density="compact">
                  {logsError ? (
                    <Banner kind="inline" status="error">
                      Could not load logs for this evaluation.
                    </Banner>
                  ) : (
                    <LogViewer
                      logs={logs?.data ?? []}
                      isLoading={isLoadingLogs}
                      logStatus={logStatusForJob(job?.status)}
                      downloadFilename={`anonymizer-evaluation-${anonymizerEvaluateJobName}-logs.txt`}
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
