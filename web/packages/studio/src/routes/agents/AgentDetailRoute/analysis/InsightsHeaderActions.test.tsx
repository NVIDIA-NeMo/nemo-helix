// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { useCompassGetAnalysisConfig } from '@nemo/sdk/generated/compass/compass-analysis-configs';
import { ThemeProvider } from '@nvidia/foundations-react-core';
import { useLatestAnalysisRunStatus } from '@studio/api/useLatestAnalysisRun';
import { InsightsHeaderActions } from '@studio/routes/agents/AgentDetailRoute/analysis/InsightsHeaderActions';
import { analysisConfig, analysisConfigQuery } from '@studio/tests/util/analysisConfig';
import { render, screen } from '@testing-library/react';
import userEvent from '@testing-library/user-event';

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
  GetInsightsModal: ({ config }: { config?: { id: string } }) => (
    <div role="dialog" aria-label="Get Insights dialog">
      {config ? `config ${config.id}` : 'no config'}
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
      <InsightsHeaderActions workspace="demo-epa" agent="email-security-triage" />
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
