// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { fetchAllPages } from '@nemo/common/src/api/fetchAllPages';
import { AccessibleTitle } from '@nemo/common/src/components/AccessibleTitle';
import { CancelJobButton } from '@nemo/common/src/components/CancelJobButton';
import { KVPair } from '@nemo/common/src/components/KVPair';
import { LoadingButton } from '@nemo/common/src/components/LoadingButton';
import { LogViewer } from '@nemo/common/src/components/LogViewer';
import { RelativeTime } from '@nemo/common/src/components/RelativeTime';
import { StatusBadge } from '@nemo/common/src/components/StatusBadge';
import { CJobCancellableStatuses } from '@nemo/common/src/constants/query';
import { useJobLogs } from '@nemo/common/src/hooks/useJobLogs';
import { getJobRefetchInterval } from '@nemo/common/src/utils/query';
import { IconClipboard, FolderOpen, IconDocument } from '@nemo/icons/icons';
import {
  jobsListJobAttempts,
  jobsListAttemptSteps,
  useJobsGetJob,
  useJobsListJobResults,
} from '@nemo/sdk/generated/platform/jobs';
import {
  Anchor,
  Button,
  Flex,
  Grid,
  PageHeader,
  Panel,
  Spinner,
  Stack,
  Text,
} from '@nvidia/foundations-react-core';
import { usePageCommands } from '@studio/components/CommandPalette/pageCommands';
import { EvalRunOutcomeBanner } from '@studio/components/evaluation/EvalRunOutcomeBanner';
import { ROUTE_PARAMS } from '@studio/constants/routes';
import { useWorkspaceFromPath } from '@studio/hooks/useWorkspaceFromPath';
import { useBreadcrumbs } from '@studio/providers/breadcrumbs/useBreadcrumbs';
import { ArtifactFilesPanel } from '@studio/routes/JobDetailRoute/components/ArtifactFilesPanel';
import { resolveJobBackendLinks } from '@studio/routes/JobDetailRoute/utils';
import { getWorkspaceJobsRoute } from '@studio/routes/utils';
import { useRequiredPathParams } from '@studio/util/hooks/useRequiredPathParams';
import { skipToken, useQueries, useQuery, useQueryClient } from '@tanstack/react-query';
import { useEffect, useState, type FC } from 'react';

async function fetchAttemptLinks(
  workspace: string,
  jobId: string,
  attempt: string,
  signal: AbortSignal
) {
  const steps = await fetchAllPages((page, page_size) =>
    jobsListAttemptSteps(workspace, jobId, attempt, { page, page_size }, signal)
  );
  return resolveJobBackendLinks(steps);
}

const JobDetailPage: FC = () => {
  const workspace = useWorkspaceFromPath();
  const { jobName } = useRequiredPathParams([ROUTE_PARAMS.jobName]);

  const { data: job, isLoading: isLoadingJob } = useJobsGetJob(workspace, jobName, {
    query: {
      refetchInterval: (query) => getJobRefetchInterval(query.state.data?.status),
    },
  });

  const {
    data: logs,
    isLoading: isLoadingLogs,
    loadProgress,
    logStatus,
  } = useJobLogs({
    workspace,
    name: jobName,
    jobStatus: job?.status,
  });

  const { data: resultsData, isLoading: isLoadingResults } = useJobsListJobResults(
    workspace,
    jobName
  );

  const jobId = job?.id;
  const pollInterval = getJobRefetchInterval(job?.status);
  const currentAttempt = job?.attempt_id;
  const queryClient = useQueryClient();
  const historyCheck = useQuery({
    queryKey: ['job-has-previous-attempts', workspace, jobId, currentAttempt],
    staleTime: Infinity,
    queryFn: jobId
      ? async ({ signal }) => {
          const page = await jobsListJobAttempts(workspace, jobId, { page_size: 2 }, signal);
          return page.data.some((attempt) => attempt.id !== currentAttempt);
        }
      : skipToken,
  });
  const history = useQuery({
    queryKey: ['job-link-history', workspace, jobId, currentAttempt],
    enabled: false,
    queryFn: jobId
      ? async ({ signal }) => {
          const attempts = await fetchAllPages((page, page_size) =>
            jobsListJobAttempts(workspace, jobId, { page, page_size }, signal)
          );
          return attempts
            .filter((attempt) => attempt.id !== currentAttempt)
            .map((attempt) => attempt.id);
        }
      : skipToken,
  });
  const previous = useQueries({
    queries: (history.data ?? []).map((attempt) => ({
      queryKey: ['job-previous-attempt-links', workspace, jobId, attempt],
      queryFn: jobId
        ? ({ signal }: { signal: AbortSignal }) =>
            fetchAttemptLinks(workspace, jobId, attempt, signal)
        : skipToken,
      staleTime: Infinity,
    })),
  });
  const loadingHistory = history.isFetching || previous.some((entry) => entry.isFetching);
  const refreshHistory = () => {
    void history.refetch();
    for (const entry of previous) {
      void entry.refetch();
    }
  };
  const {
    data: currentLinks,
    isError: currentLinksFailed,
    refetch: refreshLinks,
  } = useQuery({
    queryKey: ['job-attempt-links', workspace, jobId, currentAttempt],
    enabled: !!jobId && !!currentAttempt && pollInterval !== false,
    refetchInterval: pollInterval,
    queryFn:
      jobId && currentAttempt
        ? ({ signal }) => fetchAttemptLinks(workspace, jobId, currentAttempt, signal)
        : skipToken,
  });

  useEffect(() => {
    if (!jobId || !currentAttempt || pollInterval !== false) {
      return;
    }
    let active = true;
    // A cold in-flight request would otherwise be reused, even with cancelRefetch.
    void queryClient
      .cancelQueries({
        queryKey: ['job-attempt-links', workspace, jobId, currentAttempt],
        exact: true,
      })
      .then(() => {
        if (active) {
          void refreshLinks();
        }
      });
    return () => {
      active = false;
    };
  }, [jobId, workspace, currentAttempt, pollInterval, refreshLinks, queryClient]);

  const backendLinks = [...previous.flatMap((entry) => entry.data ?? []), ...(currentLinks ?? [])];

  useBreadcrumbs({
    items: [{ href: getWorkspaceJobsRoute(workspace), slotLabel: 'Jobs' }, { slotLabel: jobName }],
  });

  const [isCancelOpen, setCancelOpen] = useState(false);

  usePageCommands([
    {
      id: 'job.cancel',
      title: 'Cancel job',
      keywords: ['stop', 'abort', jobName],
      // The button only shows for these statuses; a job already cancelling is not one of them.
      enabled: !!job?.status && CJobCancellableStatuses.includes(job.status),
      perform: () => setCancelOpen(true),
    },
  ]);

  if (isLoadingJob && !job) {
    return (
      <Flex align="center" justify="center" className="h-full w-full">
        <Spinner size="medium" aria-label="Loading job details..." />
      </Flex>
    );
  }

  const results = resultsData?.data ?? [];

  return (
    <AccessibleTitle title={`Job - ${jobName}`}>
      <Stack className="w-full p-density-2xl min-h-full" gap="density-2xl">
        <PageHeader
          slotHeading={jobName}
          slotActions={
            <Flex gap="density-md" align="center">
              <CancelJobButton
                workspace={workspace}
                jobName={jobName}
                jobStatus={job?.status}
                confirmOpen={isCancelOpen}
                onConfirmOpenChange={setCancelOpen}
              />
            </Flex>
          }
        />

        <EvalRunOutcomeBanner statusDetails={job?.status_details} />

        <Grid cols={{ base: 1, xl: 2 }} gap="density-2xl">
          <Panel
            slotHeading="Job Details"
            slotIcon={<IconClipboard />}
            elevation="high"
            density="compact"
          >
            <Stack gap="density-xl">
              <KVPair label="Name" value={job?.name ?? ''} loading={isLoadingJob} />
              <KVPair label="ID" value={job?.id ?? ''} loading={isLoadingJob} />
              <KVPair
                label="Created by"
                value={job?.created_by ?? 'Unknown'}
                loading={isLoadingJob}
              />
              <KVPair label="Source" value={job?.source ?? ''} loading={isLoadingJob} />
              <KVPair
                label="Status"
                value={job?.status ? <StatusBadge status={job.status} /> : '-'}
                loading={isLoadingJob}
              />
              {backendLinks.length > 0 ? (
                <Stack gap="density-xs">
                  <Text>Links from step status</Text>
                  {backendLinks.map((link) => (
                    <Anchor
                      key={JSON.stringify([link.stepId, link.label, link.url])}
                      href={link.url}
                      external
                    >
                      {link.label}: {link.stepName} ({new URL(link.url).host})
                    </Anchor>
                  ))}
                </Stack>
              ) : null}
              {historyCheck.data ? (
                <LoadingButton loading={loadingHistory} onClick={refreshHistory}>
                  {history.isFetched
                    ? 'Refresh previous attempt links'
                    : 'Load previous attempt links'}
                </LoadingButton>
              ) : null}
              {history.isSuccess &&
              previous.every((entry) => entry.isSuccess && !entry.data.length) ? (
                <Text>No previous attempt links.</Text>
              ) : null}
              {historyCheck.isError ||
              history.isError ||
              previous.some((entry) => entry.isError) ||
              currentLinksFailed ? (
                <Stack gap="density-xs">
                  <Text role="status">
                    Could not refresh step links. Previously loaded links may be out of date.
                  </Text>
                  <Button
                    onClick={() => {
                      if (historyCheck.isError) {
                        void historyCheck.refetch();
                      }
                      if (history.isError || previous.some((entry) => entry.isError)) {
                        refreshHistory();
                      }
                      if (currentLinksFailed) {
                        void refreshLinks();
                      }
                    }}
                  >
                    Retry links
                  </Button>
                </Stack>
              ) : null}
              <KVPair label="Description" value={job?.description || '-'} loading={isLoadingJob} />
              <KVPair label="Workspace" value={job?.workspace ?? ''} loading={isLoadingJob} />
              <KVPair
                label="Created"
                value={job?.created_at ? <RelativeTime datetime={job.created_at} /> : '-'}
                loading={isLoadingJob}
              />
              <KVPair
                label="Updated"
                value={job?.updated_at ? <RelativeTime datetime={job.updated_at} /> : '-'}
                loading={isLoadingJob}
              />
            </Stack>
          </Panel>

          <Panel
            slotHeading="Artifacts"
            slotIcon={<FolderOpen />}
            elevation="high"
            density="compact"
          >
            <ArtifactFilesPanel
              workspace={workspace}
              results={results}
              isLoading={isLoadingResults}
              jobStatus={job?.status}
            />
          </Panel>
        </Grid>

        <Panel
          slotHeading="Progress"
          slotIcon={<IconDocument />}
          elevation="high"
          density="compact"
        >
          <LogViewer
            logs={logs ?? []}
            isLoading={isLoadingLogs}
            loadProgress={loadProgress}
            logStatus={logStatus}
            downloadFilename={`job-${jobName}-logs.txt`}
          />
        </Panel>
      </Stack>
    </AccessibleTitle>
  );
};

/**
 * A fresh page for each job. The palette's Cancel command keeps its dialog state here, and React
 * would otherwise keep it when the URL moves to another job, reopening the dialog for that one.
 */
export const JobDetailRoute: FC = () => {
  const workspace = useWorkspaceFromPath();
  const { jobName } = useRequiredPathParams([ROUTE_PARAMS.jobName]);
  return <JobDetailPage key={`${workspace}/${jobName}`} />;
};
