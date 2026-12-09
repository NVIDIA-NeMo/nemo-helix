// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import type { HelixJobResponse } from '@nemo/sdk/generated/platform/schema';
import { HelixJobStatus } from '@nemo/sdk/generated/platform/schema/HelixJobStatus';
import { usePageCommands } from '@studio/components/CommandPalette/pageCommands';
import { ROUTE_PARAMS } from '@studio/constants/routes';
import { JobDetailRoute } from '@studio/routes/JobDetailRoute';
import { mockUseParams } from '@studio/tests/util/mockUseParams';
import { TestProviders } from '@studio/tests/util/TestProviders';
import { act, render, screen, waitFor, within } from '@testing-library/react';

vi.mock('@studio/components/CommandPalette/pageCommands', () => ({ usePageCommands: vi.fn() }));

const mockJob = vi.hoisted(() => ({ current: undefined as HelixJobResponse | undefined }));

vi.mock('@nemo/sdk/generated/platform/jobs', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@nemo/sdk/generated/platform/jobs')>()),
  useJobsGetJob: () => ({ data: mockJob.current, isLoading: false }),
  useJobsListJobResults: () => ({ data: { data: [] }, isLoading: false }),
  // A running job looks up its backend links; there are none here.
  jobsListJobAttempts: vi.fn().mockResolvedValue({ data: [] }),
}));

vi.mock('@nemo/common/src/hooks/useJobLogs', () => ({
  useJobLogs: () => ({ data: [], isLoading: false, loadProgress: undefined, logStatus: undefined }),
}));

vi.mock('@studio/routes/JobDetailRoute/components/ArtifactFilesPanel', () => ({
  ArtifactFilesPanel: () => null,
}));

const makeJob = (status: HelixJobStatus) =>
  ({ id: 'job-1', name: 'my-job', workspace: 'default', status }) as HelixJobResponse;

const pageActions = () => vi.mocked(usePageCommands).mock.lastCall?.[0] ?? [];
const enabledIds = () =>
  pageActions()
    .filter((a) => a.enabled !== false)
    .map((a) => a.id);

const renderRoute = () =>
  render(
    <TestProviders>
      <JobDetailRoute />
    </TestProviders>
  );

describe('JobDetailRoute palette commands', () => {
  beforeEach(() => {
    mockUseParams({ [ROUTE_PARAMS.workspace]: 'default', [ROUTE_PARAMS.jobName]: 'my-job' });
  });

  it('offers Cancel job for a running job and opens the same confirmation as the button', async () => {
    mockJob.current = makeJob(HelixJobStatus.active);
    renderRoute();

    expect(screen.getByRole('button', { name: 'Cancel Job' })).toBeInTheDocument();
    expect(enabledIds()).toEqual(['job.cancel']);

    act(() =>
      pageActions()
        .find((a) => a.id === 'job.cancel')!
        .perform()
    );

    expect(
      within(await screen.findByRole('dialog')).getByText("Cancel job 'my-job'?")
    ).toBeInTheDocument();
  });

  it("doesn't reopen the confirmation for the next job when the URL changes", async () => {
    mockJob.current = makeJob(HelixJobStatus.active);
    const { rerender } = renderRoute();
    act(() =>
      pageActions()
        .find((a) => a.id === 'job.cancel')!
        .perform()
    );
    expect(await screen.findByRole('dialog')).toBeInTheDocument();

    // e.g. Back to another job while the dialog is still open.
    mockUseParams({ [ROUTE_PARAMS.workspace]: 'default', [ROUTE_PARAMS.jobName]: 'other-job' });
    mockJob.current = { ...makeJob(HelixJobStatus.active), id: 'job-2', name: 'other-job' };
    rerender(
      <TestProviders>
        <JobDetailRoute />
      </TestProviders>
    );

    await waitFor(() => expect(screen.queryByRole('dialog')).not.toBeInTheDocument());
    expect(screen.getByRole('button', { name: 'Cancel Job' })).toBeInTheDocument();
  });

  it('offers nothing once the job has finished, like the hidden button', () => {
    mockJob.current = makeJob(HelixJobStatus.completed);
    renderRoute();

    expect(screen.queryByRole('button', { name: 'Cancel Job' })).not.toBeInTheDocument();
    expect(enabledIds()).toEqual([]);
  });
});
