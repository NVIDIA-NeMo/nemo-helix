// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { jobsListJobs } from '@nemo/sdk/generated/platform/jobs';
import type { HelixJobResponse } from '@nemo/sdk/generated/platform/schema';
import { HelixJobStatus } from '@nemo/sdk/generated/platform/schema/HelixJobStatus';
import {
  fetchRecentJobsPage,
  isJobRunning,
} from '@studio/routes/WorkspaceDashboardHomeRoute/recentJobsUtils';

vi.mock('@nemo/sdk/generated/platform/jobs', () => ({ jobsListJobs: vi.fn() }));

describe('isJobRunning', () => {
  it.each([HelixJobStatus.created, HelixJobStatus.active, HelixJobStatus.pausing])(
    'counts %s as running',
    (status) => {
      expect(isJobRunning(status)).toBe(true);
    }
  );

  it.each([HelixJobStatus.paused, HelixJobStatus.completed, HelixJobStatus.error])(
    'does not count %s as running',
    (status) => {
      expect(isJobRunning(status)).toBe(false);
    }
  );

  it('counts a status newer than this bundle as running', () => {
    expect(isJobRunning('queued' as HelixJobStatus)).toBe(true);
  });
});

describe('fetchRecentJobsPage', () => {
  const job = (id: string, created_at: string) =>
    ({ id, created_at }) as unknown as HelixJobResponse;
  const page = (data: HelixJobResponse[], total: number) => ({
    data,
    pagination: { page: 1, page_size: 100, current_page_size: data.length, total_results: total },
  });

  beforeEach(() => {
    vi.mocked(jobsListJobs).mockReset();
  });

  it('merges both halves newest first, slices the page, and sums totals', async () => {
    vi.mocked(jobsListJobs)
      .mockResolvedValueOnce(
        page([job('a', '2026-01-03T00:00:00Z'), job('c', '2026-01-01T00:00:00Z')], 2) as never
      )
      .mockResolvedValueOnce(
        page([job('b', '2026-01-02T00:00:00Z'), job('d', '2025-12-31T00:00:00Z')], 7) as never
      );

    const result = await fetchRecentJobsPage('ws', '2026-01-01T00:00:00Z', 1, 2);

    expect(result.data.map((j) => j.id)).toEqual(['c', 'd']);
    expect(result.pagination?.total_results).toBe(9);
    expect(result.pagination?.page).toBe(2);
    // Each half is asked for everything up to the end of the requested page.
    const params = vi.mocked(jobsListJobs).mock.calls.map((c) => c[1]);
    expect(params.every((p) => p?.page === 1 && p?.page_size === 4)).toBe(true);
  });
});
