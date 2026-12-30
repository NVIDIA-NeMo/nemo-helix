// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { useToast } from '@nemo/common/src/providers/toast/useToast';
import { createToastMock } from '@nemo/common/src/providers/toast/useToastMock';
import type { AnalysisConfig } from '@nemo/sdk/generated/compass/schema';
import { ThemeProvider } from '@nvidia/foundations-react-core';
import { queryClient } from '@studio/api/queryClient';
import { InsightsSettingsModal } from '@studio/routes/agents/AgentDetailRoute/analysis/InsightsSettingsModal';
import {
  AnalysisConfigPartialSaveError,
  saveAnalysisConfig,
} from '@studio/routes/agents/AgentDetailRoute/analysis/saveAnalysisConfig';
import { analysisConfig } from '@studio/tests/util/analysisConfig';
import { render, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';

vi.mock('@nemo/common/src/providers/toast/useToast');

vi.mock('@nemo/sdk/generated/compass/compass-analysis-configs', () => ({
  getCompassGetAnalysisConfigQueryKey: vi.fn((workspace: string, agent: string) => [
    'analysis-config',
    workspace,
    agent,
  ]),
}));

vi.mock('@studio/api/queryClient', () => ({
  queryClient: { invalidateQueries: vi.fn() },
}));

vi.mock(
  '@studio/routes/agents/AgentDetailRoute/analysis/saveAnalysisConfig',
  async (importOriginal) => ({
    ...(await importOriginal<
      typeof import('@studio/routes/agents/AgentDetailRoute/analysis/saveAnalysisConfig')
    >()),
    saveAnalysisConfig: vi.fn(),
  })
);

vi.mock('@nemo/common/src/components/ModelSelectV2', () => ({
  WorkspaceModelSelect: ({
    value,
    onValueChange,
    ...props
  }: {
    value: { model: string } | null;
    onValueChange: (next: { model: string }) => void;
    'aria-label': string;
  }) => (
    <input
      aria-label={props['aria-label']}
      value={value?.model ?? ''}
      onChange={(event) => onValueChange({ model: event.target.value })}
    />
  ),
}));

const save = vi.mocked(saveAnalysisConfig);
const invalidateQueries = vi.mocked(queryClient.invalidateQueries);
const onClose = vi.fn();

const renderModal = (config?: AnalysisConfig) =>
  render(
    <ThemeProvider>
      <InsightsSettingsModal
        workspace="demo-epa"
        agent="email-security-triage"
        config={config}
        onClose={onClose}
      />
    </ThemeProvider>
  );

const saveButton = () => screen.getByRole('button', { name: 'Save' });

let toast = createToastMock();

beforeEach(() => {
  vi.clearAllMocks();
  toast = createToastMock();
  vi.mocked(useToast).mockReturnValue(toast);
  invalidateQueries.mockResolvedValue(undefined);
});

describe('InsightsSettingsModal', () => {
  it('saves edited models with the periodic switch, then refreshes the config and closes', async () => {
    const user = userEvent.setup();
    const stored = analysisConfig();
    save.mockResolvedValue(analysisConfig({ enabled: false }));

    renderModal(stored);
    await user.clear(screen.getByLabelText('Default model'));
    await user.type(screen.getByLabelText('Default model'), 'demo-epa/new-slow');
    await user.click(screen.getByRole('switch', { name: 'Run periodic analysis' }));
    await user.click(saveButton());

    await waitFor(() => expect(toast.success).toHaveBeenCalledWith('Insights settings saved.'));
    expect(save).toHaveBeenCalledWith(
      'demo-epa',
      'email-security-triage',
      { enabled: false, defaultModel: 'demo-epa/new-slow', fastModel: 'demo-epa/fast' },
      stored
    );
    expect(invalidateQueries).toHaveBeenCalledWith({
      queryKey: ['analysis-config', 'demo-epa', 'email-security-triage'],
    });
    expect(onClose).toHaveBeenCalled();
  });

  it('requires both models for an agent with no config', async () => {
    const user = userEvent.setup();

    renderModal();
    expect(saveButton()).toBeDisabled();
    await user.type(screen.getByLabelText('Default model'), 'demo-epa/slow');
    expect(saveButton()).toBeDisabled();
    await user.type(screen.getByLabelText('Fast model'), 'demo-epa/fast');

    expect(saveButton()).toBeEnabled();
  });

  it('flags a stored model that is not workspace-qualified', () => {
    renderModal(analysisConfig({ fast_model: 'legacy-fast' }));

    expect(
      screen.getByText(
        'Stored value "legacy-fast" is not workspace-qualified. Pick a model to replace it.'
      )
    ).toBeInTheDocument();
    expect(saveButton()).toBeDisabled();
  });

  it('refreshes the config and stays open when the disable step fails', async () => {
    const user = userEvent.setup();
    save.mockRejectedValue(new AnalysisConfigPartialSaveError(new Error('boom')));

    renderModal(analysisConfig({ enabled: false }));
    await user.click(saveButton());

    await waitFor(() => expect(toast.error).toHaveBeenCalled());
    expect(vi.mocked(toast.error).mock.calls[0][0]).toContain('may still be enabled');
    expect(invalidateQueries).toHaveBeenCalledWith({
      queryKey: ['analysis-config', 'demo-epa', 'email-security-triage'],
    });
    expect(onClose).not.toHaveBeenCalled();
  });
});
