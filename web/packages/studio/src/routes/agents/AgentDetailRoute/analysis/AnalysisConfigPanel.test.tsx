// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { useToast } from '@nemo/common/src/providers/toast/useToast';
import { createToastMock } from '@nemo/common/src/providers/toast/useToastMock';
import {
  getCompassGetAnalysisConfigQueryKey,
  useCompassGetAnalysisConfig,
} from '@nemo/sdk/generated/compass/compass-analysis-configs';
import type { AnalysisConfig } from '@nemo/sdk/generated/compass/schema';
import { ThemeProvider } from '@nvidia/foundations-react-core';
import type { InsightsTriggerResult } from '@studio/api/insightsAnalysis';
import { queryClient } from '@studio/api/queryClient';
import { type LatestAnalysisRun, useLatestAnalysisRun } from '@studio/api/useLatestAnalysisRun';
import { useTriggerInsightsRun } from '@studio/api/useTriggerInsightsRun';
import { AnalysisConfigPanel } from '@studio/routes/agents/AgentDetailRoute/analysis/AnalysisConfigPanel';
import {
  AnalysisConfigPartialSaveError,
  saveAnalysisConfig,
} from '@studio/routes/agents/AgentDetailRoute/analysis/saveAnalysisConfig';
import { render, screen, waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { MemoryRouter } from 'react-router';

vi.mock('@nemo/common/src/providers/toast/useToast');

vi.mock('@nemo/sdk/generated/compass/compass-analysis-configs', () => ({
  useCompassGetAnalysisConfig: vi.fn(),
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

const PICKED_MODELS = { default_model: 'demo-epa/picked-slow', fast_model: 'demo-epa/picked-fast' };

vi.mock('@studio/routes/agents/AgentDetailRoute/analysis/RunAnalysisModal', () => ({
  RunAnalysisModal: ({
    agent,
    onRun,
  }: {
    agent: string;
    onRun: (variables: { agent: string; overrides: typeof PICKED_MODELS }) => void;
  }) => (
    <div role="dialog">
      <button onClick={() => onRun({ agent, overrides: PICKED_MODELS })}>
        Run insight analysis
      </button>
    </div>
  ),
}));

vi.mock('@studio/api/useLatestAnalysisRun', () => ({
  useLatestAnalysisRun: vi.fn(),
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

const useConfig = vi.mocked(useCompassGetAnalysisConfig);
const save = vi.mocked(saveAnalysisConfig);
const invalidateQueries = vi.mocked(queryClient.invalidateQueries);
const mutateRun = vi.fn();

const mockTriggerRun = ({
  isPending = false,
  result,
}: { isPending?: boolean; result?: InsightsTriggerResult } = {}) => {
  mutateRun.mockImplementation(
    (_variables: unknown, options?: { onSuccess?: (data: InsightsTriggerResult) => void }) => {
      if (result) {
        options?.onSuccess?.(result);
      }
    }
  );
  vi.mocked(useTriggerInsightsRun).mockReturnValue({
    mutate: mutateRun,
    isPending,
  } as unknown as ReturnType<typeof useTriggerInsightsRun>);
};

const mockLatestRun = (
  latestRun?: Partial<LatestAnalysisRun>,
  isActive = false,
  blocksNewRun = isActive
) =>
  vi.mocked(useLatestAnalysisRun).mockReturnValue({
    latestRun: latestRun && {
      name: 'analysis-run-1',
      requestedAt: new Date(Date.now() - 125_000).toISOString(),
      ...latestRun,
    },
    isActive,
    blocksNewRun,
  });

const config = (overrides: Partial<AnalysisConfig> = {}): AnalysisConfig => ({
  id: 'insights-analysis-config-1',
  entity_id: 'insights-analysis-config-1',
  parent: 'ws-default',
  db_version: 1,
  name: 'email-security-triage',
  workspace: 'demo-epa',
  agent: 'email-security-triage',
  enabled: true,
  default_model: 'demo-epa/slow',
  fast_model: 'demo-epa/fast',
  created_at: '2026-08-14T09:00:00Z',
  created_by: 'user@example.com',
  updated_at: '2026-08-14T09:00:00Z',
  updated_by: 'user@example.com',
  ...overrides,
});

type ConfigQueryResult = ReturnType<typeof useCompassGetAnalysisConfig>;

const queryResult = (data: AnalysisConfig | undefined): ConfigQueryResult =>
  ({
    data,
    isLoading: false,
    isError: data === undefined,
    error: data === undefined ? { response: { status: 404 } } : null,
  }) as ConfigQueryResult;

const renderPanel = (agent: string) =>
  render(
    <ThemeProvider>
      <MemoryRouter>
        <AnalysisConfigPanel workspace="demo-epa" agent={agent} />
      </MemoryRouter>
    </ThemeProvider>
  );

let toast = createToastMock();

beforeEach(() => {
  vi.clearAllMocks();
  toast = createToastMock();
  vi.mocked(useToast).mockReturnValue(toast);
  invalidateQueries.mockResolvedValue(undefined);
  mockTriggerRun();
  mockLatestRun();
});

describe('AnalysisConfigPanel', () => {
  it('refreshes the config and reports a partial commit when the disable step fails', async () => {
    const user = userEvent.setup();
    useConfig.mockReturnValue(queryResult(config({ enabled: false })));
    save.mockRejectedValue(new AnalysisConfigPartialSaveError(new Error('boom')));

    renderPanel('email-security-triage');

    await user.click(screen.getByRole('button', { name: 'Edit' }));
    await user.clear(screen.getByLabelText('Default model'));
    await user.type(screen.getByLabelText('Default model'), 'demo-epa/new-slow');
    await user.click(screen.getByRole('button', { name: 'Save' }));

    await waitFor(() => expect(toast.error).toHaveBeenCalled());
    expect(vi.mocked(toast.error).mock.calls[0][0]).toContain('may still be enabled');
    expect(toast.success).not.toHaveBeenCalled();

    expect(getCompassGetAnalysisConfigQueryKey).toHaveBeenCalledWith(
      'demo-epa',
      'email-security-triage'
    );
    expect(invalidateQueries).toHaveBeenCalledWith({
      queryKey: ['analysis-config', 'demo-epa', 'email-security-triage'],
    });

    // The save failed, so the panel keeps the draft open instead of claiming success.
    expect(screen.getByRole('button', { name: 'Save' })).toBeInTheDocument();
  });

  it('refreshes the config after a successful save', async () => {
    const user = userEvent.setup();
    useConfig.mockReturnValue(queryResult(config()));
    save.mockResolvedValue(config({ enabled: false }));

    renderPanel('email-security-triage');

    await user.click(screen.getByRole('button', { name: 'Edit' }));
    await user.click(screen.getByRole('button', { name: 'Save' }));

    await waitFor(() => expect(toast.success).toHaveBeenCalled());
    expect(invalidateQueries).toHaveBeenCalledWith({
      queryKey: ['analysis-config', 'demo-epa', 'email-security-triage'],
    });
  });

  it('drops the draft and leaves edit mode when the agent changes with no config on either', async () => {
    const user = userEvent.setup();
    useConfig.mockReturnValue(queryResult(undefined));

    const { rerender } = renderPanel('email-security-triage');

    await user.click(screen.getByRole('button', { name: 'Edit' }));
    await user.type(screen.getByLabelText('Default model'), 'demo-epa/slow');
    expect(screen.getByLabelText('Default model')).toHaveValue('demo-epa/slow');

    rerender(
      <ThemeProvider>
        <MemoryRouter>
          <AnalysisConfigPanel workspace="demo-epa" agent="other-agent" />
        </MemoryRouter>
      </ThemeProvider>
    );

    expect(screen.getByRole('button', { name: 'Edit' })).toBeInTheDocument();
    expect(screen.queryByRole('button', { name: 'Save' })).not.toBeInTheDocument();

    await user.click(screen.getByRole('button', { name: 'Edit' }));
    expect(screen.getByLabelText('Default model')).toHaveValue('');
    expect(save).not.toHaveBeenCalled();
  });

  it('queues an analysis run for the agent and reports the job', async () => {
    const user = userEvent.setup();
    useConfig.mockReturnValue(queryResult(config()));
    mockTriggerRun({
      result: { agent: 'email-security-triage', status: 'started', jobName: 'analysis-run-1' },
    });

    renderPanel('email-security-triage');

    await user.click(screen.getByRole('button', { name: 'Run analysis now' }));
    await user.click(screen.getByRole('button', { name: 'Run insight analysis' }));

    expect(mutateRun).toHaveBeenCalledWith(
      {
        agent: 'email-security-triage',
        overrides: PICKED_MODELS,
        options: { storedConfig: config() },
      },
      expect.anything()
    );
    expect(save).not.toHaveBeenCalled();
    expect(toast.success).toHaveBeenCalledWith('Queued analysis run "analysis-run-1".');
    expect(screen.queryByRole('dialog')).not.toBeInTheDocument();
  });

  it('reports why a run did not start', async () => {
    const user = userEvent.setup();
    useConfig.mockReturnValue(queryResult(config()));
    mockTriggerRun({
      result: {
        agent: 'email-security-triage',
        status: 'error',
        message: 'Could not reach the Jobs service.',
      },
    });

    renderPanel('email-security-triage');

    await user.click(screen.getByRole('button', { name: 'Run analysis now' }));
    await user.click(screen.getByRole('button', { name: 'Run insight analysis' }));

    expect(toast.error).toHaveBeenCalledWith('Could not reach the Jobs service.');
    expect(toast.success).not.toHaveBeenCalled();
    expect(screen.getByRole('dialog')).toBeInTheDocument();
  });

  it('disables Run analysis now while a run is pending', () => {
    useConfig.mockReturnValue(queryResult(config()));
    mockTriggerRun({ isPending: true });

    renderPanel('email-security-triage');

    expect(screen.getByRole('button', { name: /Run analysis now/ })).toBeDisabled();
  });

  it('saves the picked models with periodic analysis off before the first run', async () => {
    const user = userEvent.setup();
    useConfig.mockReturnValue(queryResult(undefined));
    const saved = config({ enabled: false, ...PICKED_MODELS });
    save.mockResolvedValue(saved);
    mockTriggerRun({
      result: { agent: 'email-security-triage', status: 'started', jobName: 'analysis-run-1' },
    });

    renderPanel('email-security-triage');

    await user.click(screen.getByRole('button', { name: 'Run analysis now' }));
    await user.click(screen.getByRole('button', { name: 'Run insight analysis' }));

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
    expect(toast.success).toHaveBeenCalledWith('Queued analysis run "analysis-run-1".');
  });

  it('does not start the first run when saving its models fails', async () => {
    const user = userEvent.setup();
    useConfig.mockReturnValue(queryResult(undefined));
    save.mockRejectedValue(new Error('Model not found.'));

    renderPanel('email-security-triage');

    await user.click(screen.getByRole('button', { name: 'Run analysis now' }));
    await user.click(screen.getByRole('button', { name: 'Run insight analysis' }));

    await waitFor(() => expect(toast.error).toHaveBeenCalledWith('Model not found.'));
    expect(mutateRun).not.toHaveBeenCalled();
    expect(screen.getByRole('dialog')).toBeInTheDocument();
  });

  it('disables Run analysis now when the config cannot be read', () => {
    useConfig.mockReturnValue({
      data: undefined,
      isLoading: false,
      isError: true,
      error: { response: { status: 500 } },
    } as ConfigQueryResult);

    renderPanel('email-security-triage');

    expect(screen.getByRole('button', { name: 'Run analysis now' })).toBeDisabled();
  });

  it('shows no latest run row before the agent has been analyzed', () => {
    useConfig.mockReturnValue(queryResult(config()));

    renderPanel('email-security-triage');

    expect(screen.queryByTestId('latest-analysis-run')).not.toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'Run analysis now' })).toBeEnabled();
  });

  it('shows a queued run and disables Run analysis now', () => {
    useConfig.mockReturnValue(queryResult(config()));
    mockLatestRun({ status: 'created' }, true);

    renderPanel('email-security-triage');

    const row = within(screen.getByTestId('latest-analysis-run'));
    expect(row.getByText('Queued')).toBeInTheDocument();
    expect(row.getByText(/still in progress/)).toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'Run analysis now' })).toBeDisabled();
  });

  it('shows when a running run was requested', () => {
    useConfig.mockReturnValue(queryResult(config()));
    mockLatestRun({ status: 'active' }, true);

    renderPanel('email-security-triage');

    const row = within(screen.getByTestId('latest-analysis-run'));
    expect(row.getByText('Running')).toBeInTheDocument();
    expect(row.getByText(/requested/)).toBeInTheDocument();
    expect(row.getByRole('button', { name: 'View job' })).toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'Run analysis now' })).toBeDisabled();
  });

  it('keeps Run analysis now disabled while a newly listed run is still loading', () => {
    useConfig.mockReturnValue(queryResult(config()));
    mockLatestRun(undefined, false, true);

    renderPanel('email-security-triage');

    expect(screen.getByRole('button', { name: 'Run analysis now' })).toBeDisabled();
  });

  it('shows a finished run and allows another', () => {
    useConfig.mockReturnValue(queryResult(config()));
    mockLatestRun({ status: 'completed' });

    renderPanel('email-security-triage');

    const row = within(screen.getByTestId('latest-analysis-run'));
    expect(row.getByText('Completed')).toBeInTheDocument();
    expect(row.getByText(/requested/)).toBeInTheDocument();
    expect(row.queryByText(/still in progress/)).not.toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'Run analysis now' })).toBeEnabled();
  });

  it('labels a failed run', () => {
    useConfig.mockReturnValue(queryResult(config()));
    mockLatestRun({ status: 'error' });

    renderPanel('email-security-triage');

    expect(
      within(screen.getByTestId('latest-analysis-run')).getByText('Failed')
    ).toBeInTheDocument();
  });
});
