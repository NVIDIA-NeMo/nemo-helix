// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { fetchAllPages } from '@nemo/common/src/api/fetchAllPages';
import { LoadingButton } from '@nemo/common/src/components/LoadingButton';
import { getJobRefetchInterval } from '@nemo/common/src/utils/query';
import { jobsListJobAttempts, jobsListAttemptSteps } from '@nemo/sdk/generated/platform/jobs';
import type { HelixJobStepWithContext, HelixJobStatus } from '@nemo/sdk/generated/platform/schema';
import { Anchor, Button, Stack, Text } from '@nvidia/foundations-react-core';
import { skipToken, useQueries, useQuery, useQueryClient } from '@tanstack/react-query';
import { useEffect } from 'react';

interface BackendLink {
  label: string;
  url: string;
}

function isBackendLink(value: unknown): value is BackendLink {
  if (
    typeof value !== 'object' ||
    value === null ||
    !('label' in value) ||
    typeof value.label !== 'string' ||
    !value.label.trim() ||
    !('url' in value) ||
    typeof value.url !== 'string'
  ) {
    return false;
  }
  try {
    const url = new URL(value.url);
    return (
      (url.protocol === 'https:' || url.protocol === 'http:') && !url.username && !url.password
    );
  } catch {
    return false;
  }
}

const resolveJobBackendLinks = (steps: ReadonlyArray<HelixJobStepWithContext>) =>
  steps.flatMap((step) => {
    const links: unknown = step.status_details?.links;
    if (!Array.isArray(links)) {
      return [];
    }
    const unique = new Map<string, BackendLink>();
    for (const link of links) {
      if (isBackendLink(link)) {
        const url = new URL(link.url).href;
        unique.set(JSON.stringify([link.label, url]), { label: link.label, url });
      }
    }
    return Array.from(unique.values(), (link) => ({
      ...link,
      stepId: step.id,
      stepName: step.name,
    }));
  });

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

interface JobBackendLinksProps {
  workspace: string;
  jobId?: string;
  currentAttempt?: string;
  status?: HelixJobStatus;
}

export function JobBackendLinks({
  workspace,
  jobId,
  currentAttempt,
  status,
}: JobBackendLinksProps) {
  const pollInterval = getJobRefetchInterval(status);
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

  return (
    <>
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
          {history.isFetched ? 'Refresh previous attempt links' : 'Load previous attempt links'}
        </LoadingButton>
      ) : null}
      {history.isSuccess && previous.every((entry) => entry.isSuccess && !entry.data.length) ? (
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
    </>
  );
}
