// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { useToast } from '@nemo/common/src/providers/toast/useToast';
import { createToastMock } from '@nemo/common/src/providers/toast/useToastMock';
import type { AnalysisConfig } from '@nemo/sdk/generated/compass/schema';
import type { InsightsTriggerResult } from '@studio/api/insightsAnalysis';
import { queryClient } from '@studio/api/queryClient';
import { useTriggerInsightsRun } from '@studio/api/useTriggerInsightsRun';
import { GetInsightsModal } from '@studio/routes/agents/AgentDetailRoute/analysis/GetInsightsModal';
import { saveAnalysisConfig } from '@studio/routes/agents/AgentDetailRoute/analysis/saveAnalysisConfig';
import { analysisConfig } from '@studio/tests/util/analysisConfig';
import { render, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';

const PICKED_MODELS = { default_model: 'demo-epa/picked-slow', fast_model: 'demo-epa/picked-fast' };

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

vi.mock('@studio/api/useTriggerInsightsRun', () => ({
  useTriggerInsightsRun: vi.fn(),
}));

vi.mock('@studio/routes/agents/AgentDetailRoute/analysis/saveAnalysisConfig', () => ({
  saveAnalysisConfig: vi.fn(),
}));

vi.mock('@studio/routes/agents/AgentDetailRoute/analysis/RunAnalysisModal', () => ({
  RunAnalysisModal: ({
    agent,
    onRun,
  }: {
    agent: string;
    onRun: (variables: { agent: string; overrides: typeof PICKED_MODELS }) => void;
  }) => (
    <div role="dialog">
      <button onClick={() => onRun({ agent, overrides: PICKED_MODELS })}>Get Insights</button>
    </div>
  ),
}));

const save = vi.mocked(saveAnalysisConfig);
const invalidateQueries = vi.mocked(queryClient.invalidateQueries);
const mutateRun = vi.fn();
const onClose = vi.fn();
const onStarted = vi.fn();

const mockTriggerRun = (result?: InsightsTriggerResult) => {
  mutateRun.mockImplementation(
    (_variables: unknown, options?: { onSuccess?: (data: InsightsTriggerResult) => void }) => {
      if (result) {
        options?.onSuccess?.(result);
      }
    }
  );
  vi.mocked(useTriggerInsightsRun).mockReturnValue({
    mutate: mutateRun,
    isPending: false,
  } as unknown as ReturnType<typeof useTriggerInsightsRun>);
};

const renderModal = (config?: AnalysisConfig) =>
  render(
    <GetInsightsModal
      workspace="demo-epa"
      agent="email-security-triage"
      config={config}
      onClose={onClose}
      onStarted={onStarted}
    />
  );

let toast = createToastMock();

beforeEach(() => {
  vi.clearAllMocks();
  toast = createToastMock();
  vi.mocked(useToast).mockReturnValue(toast);
  invalidateQueries.mockResolvedValue(undefined);
  mockTriggerRun();
});

describe('GetInsightsModal', () => {
  it('queues a run with the stored config, reports the job and hands off to the jobs view', async () => {
    const user = userEvent.setup();
    mockTriggerRun({
      agent: 'email-security-triage',
      status: 'started',
      jobName: 'analysis-run-1',
    });

    renderModal(analysisConfig());
    await user.click(screen.getByRole('button', { name: 'Get Insights' }));

    expect(mutateRun).toHaveBeenCalledWith(
      {
        agent: 'email-security-triage',
        overrides: PICKED_MODELS,
        options: { storedConfig: analysisConfig() },
      },
      expect.anything()
    );
    expect(save).not.toHaveBeenCalled();
    expect(toast.success).toHaveBeenCalledWith('Queued analysis run "analysis-run-1".');
    expect(onStarted).toHaveBeenCalled();
  });

  it('reports why a run did not start and stays open', async () => {
    const user = userEvent.setup();
    mockTriggerRun({
      agent: 'email-security-triage',
      status: 'error',
      message: 'Could not reach the Jobs service.',
    });

    renderModal(analysisConfig());
    await user.click(screen.getByRole('button', { name: 'Get Insights' }));

    expect(toast.error).toHaveBeenCalledWith('Could not reach the Jobs service.');
    expect(onStarted).not.toHaveBeenCalled();
  });

  it('saves the picked models with periodic analysis off before the first run', async () => {
    const user = userEvent.setup();
    const saved = analysisConfig({ enabled: false, ...PICKED_MODELS });
    save.mockResolvedValue(saved);

    renderModal();
    await user.click(screen.getByRole('button', { name: 'Get Insights' }));

    await waitFor(() => expect(mutateRun).toHaveBeenCalled());
    expect(save).toHaveBeenCalledWith(
      'demo-epa',
      'email-security-triage',
      { enabled: false, defaultModel: 'demo-epa/picked-slow', fastModel: 'demo-epa/picked-fast' },
      undefined
    );
    expect(mutateRun).toHaveBeenCalledWith(
      {
        agent: 'email-security-triage',
        overrides: PICKED_MODELS,
        options: { storedConfig: saved },
      },
      expect.anything()
    );
    expect(invalidateQueries).toHaveBeenCalledWith({
      queryKey: ['analysis-config', 'demo-epa', 'email-security-triage'],
    });
  });

  it('finishes turning periodic analysis off when a first run is retried after a partial save', async () => {
    const user = userEvent.setup();
    const halfSaved = analysisConfig({ enabled: true, ...PICKED_MODELS });
    const saved = analysisConfig({ enabled: false, ...PICKED_MODELS });
    save.mockRejectedValueOnce(new Error('Analysis could not be turned off.'));
    save.mockResolvedValueOnce(saved);

    const { rerender } = renderModal();
    await user.click(screen.getByRole('button', { name: 'Get Insights' }));
    await waitFor(() =>
      expect(toast.error).toHaveBeenCalledWith('Analysis could not be turned off.')
    );
    expect(mutateRun).not.toHaveBeenCalled();

    rerender(
      <GetInsightsModal
        workspace="demo-epa"
        agent="email-security-triage"
        config={halfSaved}
        onClose={onClose}
        onStarted={onStarted}
      />
    );
    await user.click(screen.getByRole('button', { name: 'Get Insights' }));

    await waitFor(() => expect(mutateRun).toHaveBeenCalled());
    expect(save).toHaveBeenLastCalledWith(
      'demo-epa',
      'email-security-triage',
      { enabled: false, defaultModel: 'demo-epa/picked-slow', fastModel: 'demo-epa/picked-fast' },
      halfSaved
    );
    expect(mutateRun).toHaveBeenCalledWith(
      expect.objectContaining({ options: { storedConfig: saved } }),
      expect.anything()
    );
  });

  it('retries a first run that failed to start with the saved config when the refetch fails', async () => {
    const user = userEvent.setup();
    const saved = analysisConfig({ enabled: false, ...PICKED_MODELS });
    save.mockResolvedValue(saved);
    mockTriggerRun({
      agent: 'email-security-triage',
      status: 'error',
      message: 'Could not reach the Jobs service.',
    });

    renderModal();
    await user.click(screen.getByRole('button', { name: 'Get Insights' }));
    await waitFor(() => expect(mutateRun).toHaveBeenCalledTimes(1));
    await user.click(screen.getByRole('button', { name: 'Get Insights' }));

    await waitFor(() => expect(mutateRun).toHaveBeenCalledTimes(2));
    expect(save).toHaveBeenCalledTimes(1);
    expect(mutateRun).toHaveBeenLastCalledWith(
      expect.objectContaining({ options: { storedConfig: saved } }),
      expect.anything()
    );
  });

  it('does not start the first run when saving its models fails', async () => {
    const user = userEvent.setup();
    save.mockRejectedValue(new Error('Model not found.'));

    renderModal();
    await user.click(screen.getByRole('button', { name: 'Get Insights' }));

    await waitFor(() => expect(toast.error).toHaveBeenCalledWith('Model not found.'));
    expect(mutateRun).not.toHaveBeenCalled();
    expect(onStarted).not.toHaveBeenCalled();
  });
});
