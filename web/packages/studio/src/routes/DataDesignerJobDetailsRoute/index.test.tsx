// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import type { CreateJob as DataDesignerJob } from '@nemo/sdk/generated/data-designer/schema';
import { HelixJobStatus } from '@nemo/sdk/generated/platform/schema/HelixJobStatus';
import { usePageCommands } from '@studio/components/CommandPalette/pageCommands';
import { ROUTES } from '@studio/constants/routes';
import { DataDesignerJobDetailsRoute } from '@studio/routes/DataDesignerJobDetailsRoute';
import { useDataDesignerArtifactsFileset } from '@studio/routes/DataDesignerJobDetailsRoute/useDataDesignerArtifactsFileset';
import { useDataDesignerJobFromRoute } from '@studio/routes/DataDesignerJobDetailsRoute/useDataDesignerJobFromRoute';
import { renderRoute } from '@studio/tests/util/render';
import { act, screen } from '@testing-library/react';

vi.mock('@studio/components/CommandPalette/pageCommands', () => ({ usePageCommands: vi.fn() }));
vi.mock('@studio/routes/DataDesignerJobDetailsRoute/useDataDesignerJobFromRoute');
vi.mock('@studio/routes/DataDesignerJobDetailsRoute/useDataDesignerArtifactsFileset');
vi.mock('@studio/routes/DataDesignerJobDetailsRoute/DatasetProfilerSection', () => ({
  DatasetProfilerSection: () => <div>Profile section</div>,
}));
vi.mock('@studio/routes/DataDesignerJobDetailsRoute/JobDatasetEditorSection', () => ({
  JobDatasetEditorSection: () => <div>Data section</div>,
}));
vi.mock('@studio/routes/DataDesignerJobDetailsRoute/JobOutputFilesetSection', () => ({
  JobOutputFilesetSection: () => <div>Output section</div>,
}));
vi.mock('@studio/routes/DataDesignerJobDetailsRoute/JobLogsSection', () => ({
  JobLogsSection: () => <div>Logs section</div>,
}));
vi.mock('@studio/routes/DataDesignerJobDetailsRoute/DataDesignerConfigPanel', () => ({
  DataDesignerConfigPanel: ({ open }: { open: boolean }) => (open ? <div>Config panel</div> : null),
}));
vi.mock('@studio/components/DataDesignerTransformModal', () => ({
  DataDesignerTransformModal: () => <div>Transform modal</div>,
}));
vi.mock('@studio/components/FilesTable/CreateFileSplitsModal', () => ({
  CreateFileSplitsModal: () => <div>Split modal</div>,
}));

// The page and its actions menu each register; keep each id's latest action.
const pageActions = () =>
  Array.from(
    new Map(
      vi
        .mocked(usePageCommands)
        .mock.calls.flatMap(([actions]) => actions.map((a) => [a.id, a] as const))
    ).values()
  );
const enabledIds = () =>
  pageActions()
    .filter((a) => a.enabled !== false)
    .map((a) => a.id);
const perform = (id: string) =>
  act(() => {
    pageActions()
      .find((a) => a.id === id)!
      .perform();
  });

const job = {
  name: 'my-job',
  workspace: 'default',
  status: HelixJobStatus.completed,
  spec: { job_config: { num_records: 10 } },
} as unknown as DataDesignerJob;

const mockJob = (overrides: Partial<DataDesignerJob> = {}) =>
  vi.mocked(useDataDesignerJobFromRoute).mockReturnValue({
    workspace: 'default',
    jobName: 'my-job',
    job: { ...job, ...overrides },
    isLoading: false,
    isError: false,
    refetch: vi.fn(),
  } as unknown as ReturnType<typeof useDataDesignerJobFromRoute>);

const mockFiles = (paths: string[]) =>
  vi.mocked(useDataDesignerArtifactsFileset).mockReturnValue({
    filesetWorkspace: 'default',
    filesetName: 'my-job-artifacts',
    files: paths.map((path) => ({ path })),
  } as unknown as ReturnType<typeof useDataDesignerArtifactsFileset>);

const renderPage = () =>
  renderRoute(undefined, {
    history: '/workspaces/default/data-designer/jobs/my-job',
    routes: [
      { path: ROUTES.workspace.dataDesignerJobDetails, element: <DataDesignerJobDetailsRoute /> },
    ],
  });

describe('DataDesignerJobDetailsRoute page commands', () => {
  beforeEach(() => {
    vi.mocked(usePageCommands).mockClear();
  });

  it('offers the header actions and the other tabs', async () => {
    mockJob();
    mockFiles(['data.parquet']);
    renderPage();

    expect(await screen.findByText('Profile section')).toBeInTheDocument();
    expect(enabledIds()).toEqual([
      'job.transform',
      'job.split',
      'tab.data',
      'tab.output',
      'tab.logs',
      'job.view-config',
      'job.clone',
    ]);

    perform('job.transform');
    expect(await screen.findByText('Transform modal')).toBeInTheDocument();
    perform('job.view-config');
    expect(await screen.findByText('Config panel')).toBeInTheDocument();
    perform('tab.logs');
    expect(screen.getByRole('tab', { name: 'Logs' })).toHaveAttribute('aria-selected', 'true');
  });

  it('leaves out Transform and Split without output files, and offers Cancel while running', async () => {
    mockJob({ status: HelixJobStatus.active });
    mockFiles([]);
    renderPage();

    expect(await screen.findByText('Logs section')).toBeInTheDocument();
    expect(enabledIds()).toEqual([
      'tab.profile',
      'tab.data',
      'tab.output',
      'job.view-config',
      'job.clone',
      'job.cancel',
    ]);

    perform('job.cancel');
    expect(await screen.findByRole('dialog')).toBeInTheDocument();
  });
});
