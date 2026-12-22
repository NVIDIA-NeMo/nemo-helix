// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { useCompassGetAnalysisConfig } from '@nemo/sdk/generated/compass/compass-analysis-configs';
import { ThemeProvider } from '@nvidia/foundations-react-core';
import { useLatestAnalysisRunStatus } from '@studio/api/useLatestAnalysisRun';
import { InsightsHeaderActions } from '@studio/routes/agents/AgentDetailRoute/analysis/InsightsHeaderActions';
import { analysisConfig, analysisConfigQuery } from '@studio/tests/util/analysisConfig';
import { LOCATION_DISPLAY_TEST_ID } from '@studio/tests/util/constants';
import { LocationDisplay } from '@studio/tests/util/LocationDisplay';
import { render, screen } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { MemoryRouter } from 'react-router';

vi.mock('@nemo/sdk/generated/compass/compass-analysis-configs', async (importOriginal) => ({
  ...(await importOriginal<
    typeof import('@nemo/sdk/generated/compass/compass-analysis-configs')
  >()),
  useCompassGetAnalysisConfig: vi.fn(),
}));

vi.mock('@studio/api/useLatestAnalysisRun', () => ({
  useLatestAnalysisRunStatus: vi.fn(),
}));

vi.mock('@studio/routes/agents/AgentDetailRoute/analysis/GetInsightsModal', () => ({
  GetInsightsModal: ({ config, onStarted }: { config?: { id: string }; onStarted: () => void }) => (
    <div role="dialog" aria-label="Get Insights dialog">
      {config ? `config ${config.id}` : 'no config'}
      <button onClick={onStarted}>Start run</button>
    </div>
  ),
}));

vi.mock('@studio/routes/agents/AgentDetailRoute/analysis/InsightsSettingsModal', () => ({
  InsightsSettingsModal: () => <div role="dialog" aria-label="Insights settings dialog" />,
}));

const useConfig = vi.mocked(useCompassGetAnalysisConfig);

const mockBlocksNewRun = (blocksNewRun: boolean) =>
  vi.mocked(useLatestAnalysisRunStatus).mockReturnValue({
    latestRun: undefined,
    isActive: blocksNewRun,
    blocksNewRun,
  });

const renderActions = () =>
  render(
    <ThemeProvider>
      <MemoryRouter initialEntries={['/agent?tab=insights&page=3']}>
        <InsightsHeaderActions workspace="demo-epa" agent="email-security-triage" />
        <LocationDisplay />
      </MemoryRouter>
    </ThemeProvider>
  );

const getInsightsButton = () => screen.getByRole('button', { name: 'Get Insights' });
const settingsButton = () => screen.getByRole('button', { name: 'Insights settings' });

beforeEach(() => {
  vi.clearAllMocks();
  mockBlocksNewRun(false);
});

describe('InsightsHeaderActions', () => {
  it('opens Get Insights with the stored config', async () => {
    const user = userEvent.setup();
    useConfig.mockReturnValue(analysisConfigQuery(analysisConfig()));

    renderActions();
    await user.click(getInsightsButton());

    expect(screen.getByRole('dialog', { name: 'Get Insights dialog' })).toHaveTextContent(
      'config insights-analysis-config-1'
    );
  });

  it('closes Get Insights and shows the jobs view from its first page once a run starts', async () => {
    const user = userEvent.setup();
    useConfig.mockReturnValue(analysisConfigQuery(analysisConfig()));

    renderActions();
    await user.click(getInsightsButton());
    await user.click(screen.getByRole('button', { name: 'Start run' }));

    expect(screen.queryByRole('dialog')).not.toBeInTheDocument();
    expect(screen.getByTestId(LOCATION_DISPLAY_TEST_ID)).toHaveTextContent(
      '/agent?tab=insights&view=jobs'
    );
  });

  it('enables Get Insights for an agent with no config', async () => {
    const user = userEvent.setup();
    useConfig.mockReturnValue(analysisConfigQuery(undefined));

    renderActions();
    expect(getInsightsButton()).toBeEnabled();
    await user.click(getInsightsButton());

    expect(screen.getByRole('dialog', { name: 'Get Insights dialog' })).toHaveTextContent(
      'no config'
    );
  });

  it('opens Insights settings', async () => {
    const user = userEvent.setup();
    useConfig.mockReturnValue(analysisConfigQuery(analysisConfig()));

    renderActions();
    await user.click(settingsButton());

    expect(screen.getByRole('dialog', { name: 'Insights settings dialog' })).toBeInTheDocument();
  });

  it('disables both actions when the config cannot be read', () => {
    useConfig.mockReturnValue(analysisConfigQuery(undefined, 500));

    renderActions();

    expect(getInsightsButton()).toBeDisabled();
    expect(settingsButton()).toBeDisabled();
  });

  it('disables Get Insights while an earlier run is in flight', () => {
    useConfig.mockReturnValue(analysisConfigQuery(analysisConfig()));
    mockBlocksNewRun(true);

    renderActions();

    expect(getInsightsButton()).toBeDisabled();
    expect(settingsButton()).toBeEnabled();
  });
});
