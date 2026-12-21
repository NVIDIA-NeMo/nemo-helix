// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { useCompassGetAnalysisConfig } from '@nemo/sdk/generated/compass/compass-analysis-configs';
import { ThemeProvider } from '@nvidia/foundations-react-core';
import {
  type LatestAnalysisRun,
  useLatestAnalysisRun,
  useLatestAnalysisRunStatus,
} from '@studio/api/useLatestAnalysisRun';
import { AnalysisConfigPanel } from '@studio/routes/agents/AgentDetailRoute/analysis/AnalysisConfigPanel';
import { analysisConfig, analysisConfigQuery } from '@studio/tests/util/analysisConfig';
import { render, screen, within } from '@testing-library/react';
import { MemoryRouter } from 'react-router';

vi.mock('@nemo/sdk/generated/compass/compass-analysis-configs', async (importOriginal) => ({
  ...(await importOriginal<
    typeof import('@nemo/sdk/generated/compass/compass-analysis-configs')
  >()),
  useCompassGetAnalysisConfig: vi.fn(),
}));

vi.mock('@studio/api/useLatestAnalysisRun', () => ({
  useLatestAnalysisRun: vi.fn(),
  useLatestAnalysisRunStatus: vi.fn(),
}));

const useConfig = vi.mocked(useCompassGetAnalysisConfig);

const mockLatestRun = (latestRun?: Partial<LatestAnalysisRun>, isActive = false) => {
  const state = {
    latestRun: latestRun && {
      name: 'analysis-run-1',
      requestedAt: new Date(Date.now() - 125_000).toISOString(),
      ...latestRun,
    },
    isActive,
    blocksNewRun: isActive,
  };
  vi.mocked(useLatestAnalysisRun).mockReturnValue(state);
  vi.mocked(useLatestAnalysisRunStatus).mockReturnValue(state);
};

const renderPanel = () =>
  render(
    <ThemeProvider>
      <MemoryRouter>
        <AnalysisConfigPanel workspace="demo-epa" agent="email-security-triage" />
      </MemoryRouter>
    </ThemeProvider>
  );

beforeEach(() => {
  vi.clearAllMocks();
  mockLatestRun();
});

describe('AnalysisConfigPanel', () => {
  it('shows the stored models and periodic state', () => {
    useConfig.mockReturnValue(analysisConfigQuery(analysisConfig({ enabled: false })));

    renderPanel();

    expect(screen.getByText('Disabled')).toBeInTheDocument();
    expect(screen.getByText('demo-epa/slow')).toBeInTheDocument();
    expect(screen.getByText('demo-epa/fast')).toBeInTheDocument();
  });

  it('points an agent with no config at Get Insights', () => {
    useConfig.mockReturnValue(analysisConfigQuery(undefined));

    renderPanel();

    expect(screen.getByText(/Choose Get Insights to pick its models/)).toBeInTheDocument();
  });

  it('shows no latest run row before the agent has been analyzed', () => {
    useConfig.mockReturnValue(analysisConfigQuery(analysisConfig()));

    renderPanel();

    expect(screen.queryByTestId('latest-analysis-run')).not.toBeInTheDocument();
  });

  it('shows a queued run', () => {
    useConfig.mockReturnValue(analysisConfigQuery(analysisConfig()));
    mockLatestRun({ status: 'created' }, true);

    renderPanel();

    const row = within(screen.getByTestId('latest-analysis-run'));
    expect(row.getByText('Queued')).toBeInTheDocument();
    expect(row.getByText(/still in progress/)).toBeInTheDocument();
  });

  it('shows when a running run was requested', () => {
    useConfig.mockReturnValue(analysisConfigQuery(analysisConfig()));
    mockLatestRun({ status: 'active' }, true);

    renderPanel();

    const row = within(screen.getByTestId('latest-analysis-run'));
    expect(row.getByText('Running')).toBeInTheDocument();
    expect(row.getByText(/requested/)).toBeInTheDocument();
    expect(row.getByRole('button', { name: 'View job' })).toBeInTheDocument();
  });

  it('shows a finished run', () => {
    useConfig.mockReturnValue(analysisConfigQuery(analysisConfig()));
    mockLatestRun({ status: 'completed' });

    renderPanel();

    const row = within(screen.getByTestId('latest-analysis-run'));
    expect(row.getByText('Completed')).toBeInTheDocument();
    expect(row.queryByText(/still in progress/)).not.toBeInTheDocument();
  });

  it('labels a failed run', () => {
    useConfig.mockReturnValue(analysisConfigQuery(analysisConfig()));
    mockLatestRun({ status: 'error' });

    renderPanel();

    expect(
      within(screen.getByTestId('latest-analysis-run')).getByText('Failed')
    ).toBeInTheDocument();
  });
});
