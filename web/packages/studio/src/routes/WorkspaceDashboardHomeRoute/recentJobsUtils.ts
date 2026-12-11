// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { jsonFilter } from '@nemo/common/src/api/filterOperators';
import { HelixJobTerminalStatuses } from '@nemo/common/src/constants/query';
import { jobsListJobs } from '@nemo/sdk/generated/platform/jobs';
import type {
  HelixJobResponse,
  HelixJobResponsesPage,
  HelixJobsListFilter,
} from '@nemo/sdk/generated/platform/schema';
import { HelixJobListSortField } from '@nemo/sdk/generated/platform/schema/HelixJobListSortField';
import { HelixJobStatus } from '@nemo/sdk/generated/platform/schema/HelixJobStatus';
import { getHiddenJobSources } from '@studio/components/dataViews/JobsDataView/constants';

/**
 * The dashboard shows jobs in progress, or finished in the last 48 hours (`updated_at` stands in
 * for finish time). That is a single `status NOT IN terminal OR updated_at >= T` filter, but the
 * `OR` defeats every index on the entity store's JSON columns and forces a scan of the whole
 * workspace. Issuing the two halves separately lets each use its own index: the in-flight set is
 * small, and the finished set is a narrow `updated_at` range. The halves are disjoint, so their
 * totals add up.
 */
const buildInFlightFilter = (): HelixJobsListFilter =>
  jsonFilter<HelixJobsListFilter>({
    $and: [
      { source: { $nin: getHiddenJobSources() } },
      { status: { $nin: HelixJobTerminalStatuses } },
    ],
  });

const buildRecentlyFinishedFilter = (finishedSince: string): HelixJobsListFilter =>
  jsonFilter<HelixJobsListFilter>({
    $and: [
      { source: { $nin: getHiddenJobSources() } },
      { status: { $in: HelixJobTerminalStatuses } },
      { updated_at: { $gte: finishedSince } },
    ],
  });

const compareNewestFirst = (a: HelixJobResponse, b: HelixJobResponse): number => {
  const byCreated = Date.parse(b.created_at ?? '') - Date.parse(a.created_at ?? '');
  if (byCreated !== 0 && !Number.isNaN(byCreated)) {
    return byCreated;
  }
  return (a.id ?? '').localeCompare(b.id ?? '');
};

/**
 * Fetches one page of the dashboard's recent jobs, newest first. Each half is asked for every row
 * up to the end of the requested page so the merged order, and therefore the slice, is exact.
 */
export const fetchRecentJobsPage = async (
  workspace: string,
  finishedSince: string,
  pageIndex: number,
  pageSize: number,
  signal?: AbortSignal
): Promise<HelixJobResponsesPage> => {
  const window = (pageIndex + 1) * pageSize;
  const params = { page: 1, page_size: window, sort: HelixJobListSortField['-created_at'] };
  const [inFlight, finished] = await Promise.all([
    jobsListJobs(workspace, { ...params, filter: buildInFlightFilter() }, signal),
    jobsListJobs(
      workspace,
      { ...params, filter: buildRecentlyFinishedFilter(finishedSince) },
      signal
    ),
  ]);
  const merged = [...inFlight.data, ...finished.data].sort(compareNewestFirst);
  const total =
    (inFlight.pagination?.total_results ?? 0) + (finished.pagination?.total_results ?? 0);
  return {
    ...inFlight,
    data: merged.slice(pageIndex * pageSize, window),
    pagination: {
      ...inFlight.pagination,
      page: pageIndex + 1,
      page_size: pageSize,
      current_page_size: Math.min(pageSize, Math.max(0, merged.length - pageIndex * pageSize)),
      total_results: total,
      total_pages: total > 0 ? Math.ceil(total / pageSize) : 1,
    },
  };
};

export const isJobRunning = (status: HelixJobStatus): boolean =>
  !HelixJobTerminalStatuses.includes(status) && status !== HelixJobStatus.paused;
