// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import type { AgentDeployment } from '@nemo/sdk/generated/agents/schema';
import type { HelixJobLog } from '@nemo/sdk/generated/platform/schema';
import { DeploymentLogsView } from '@studio/routes/agents/AgentDetailRoute/DeploymentLogsView';
import { type SseConnect, streamSse, type StreamSseOptions } from '@studio/util/sseStream';
import { act, render, screen, waitFor } from '@testing-library/react';
import type { ComponentProps } from 'react';
import { MemoryRouter } from 'react-router';

const mocks = vi.hoisted(() => ({
  agentsStreamDeploymentLogs: vi.fn(),
  loggerWarn: vi.fn(),
  logViewerLogs: [] as HelixJobLog[][],
  streamSse: vi.fn(),
  useAgentsGetDeployment: vi.fn(),
  useAgentsGetDeploymentLogs: vi.fn(),
}));

vi.mock('@nemo/common/src/components/LogViewer', () => ({
  LogViewer: ({
    logs,
    logStatus,
    emptyMessage,
  }: {
    logs: HelixJobLog[];
    logStatus?: string;
    emptyMessage?: string;
  }) => {
    mocks.logViewerLogs.push(logs);
    return (
      <div data-testid="log-viewer" data-log-status={logStatus ?? 'none'}>
        {emptyMessage}
      </div>
    );
  },
}));

vi.mock('@nemo/common/src/utils/logger', () => ({
  logger: {
    warn: mocks.loggerWarn,
  },
}));

vi.mock('@nemo/sdk/generated/agents/agent-deployments', () => ({
  agentsStreamDeploymentLogs: mocks.agentsStreamDeploymentLogs,
  useAgentsGetDeployment: mocks.useAgentsGetDeployment,
  useAgentsGetDeploymentLogs: mocks.useAgentsGetDeploymentLogs,
}));

vi.mock('@studio/providers/auth/useOidcBearerToken', () => ({
  useOidcBearerToken: () => 'token',
}));

vi.mock('@studio/util/sseStream', () => ({
  streamSse: mocks.streamSse,
}));

const deployment = {
  name: 'calc-dep',
  status: 'running',
} as AgentDeployment;

const renderView = (props: Partial<ComponentProps<typeof DeploymentLogsView>> = {}) =>
  render(
    <MemoryRouter>
      <DeploymentLogsView workspace="default" deployment={deployment} {...props} />
    </MemoryRouter>
  );

const streamOptions = () => vi.mocked(streamSse).mock.calls.at(-1)?.[1] as StreamSseOptions;

describe('DeploymentLogsView', () => {
  beforeEach(() => {
    mocks.loggerWarn.mockReset();
    mocks.logViewerLogs.length = 0;
    mocks.streamSse.mockReset();
    mocks.streamSse.mockResolvedValue(undefined);
    mocks.useAgentsGetDeployment.mockReset();
    mocks.useAgentsGetDeployment.mockReturnValue({ data: undefined });
    mocks.useAgentsGetDeploymentLogs.mockReset();
    mocks.useAgentsGetDeploymentLogs.mockReturnValue({
      data: { data: [], next_offset: 7 },
      isLoading: false,
    });
    mocks.agentsStreamDeploymentLogs.mockReset();
  });

  it('streams deployment logs through the generated SDK call', async () => {
    renderView();

    await waitFor(() => expect(streamSse).toHaveBeenCalled());

    const connect = vi.mocked(streamSse).mock.calls[0]?.[0] as SseConnect;
    const signal = new AbortController().signal;
    await connect({ Accept: 'text/event-stream' }, signal);
    expect(mocks.agentsStreamDeploymentLogs).toHaveBeenCalledWith(
      'default',
      'calc-dep',
      { headers: { Accept: 'text/event-stream', Authorization: 'Bearer token' } },
      signal
    );
    expect(vi.mocked(streamSse).mock.calls[0]?.[1].initialLastEventId).toBe('7');
  });

  it('badges the log as live only once the stream opens', async () => {
    mocks.streamSse.mockReturnValue(new Promise(() => {}));

    renderView();

    await waitFor(() => expect(streamSse).toHaveBeenCalled());
    expect(screen.getByTestId('log-viewer')).toHaveAttribute('data-log-status', 'none');

    act(() => {
      streamOptions().onOpen?.();
    });

    expect(screen.getByTestId('log-viewer')).toHaveAttribute('data-log-status', 'live');
  });

  it('drops the live badge while reconnecting and restores it when the stream reopens', async () => {
    mocks.streamSse.mockReturnValue(new Promise(() => {}));

    renderView();
    await waitFor(() => expect(streamSse).toHaveBeenCalled());
    act(() => {
      streamOptions().onOpen?.();
    });

    act(() => {
      streamOptions().onError?.(new Error('Auth discovery timed out'));
    });
    expect(screen.getByTestId('log-viewer')).toHaveAttribute('data-log-status', 'none');

    act(() => {
      streamOptions().onOpen?.();
    });
    expect(screen.getByTestId('log-viewer')).toHaveAttribute('data-log-status', 'live');
  });

  it('appends streamed lines and skips malformed events', async () => {
    mocks.streamSse.mockReturnValue(new Promise(() => {}));

    renderView();
    await waitFor(() => expect(streamSse).toHaveBeenCalled());

    act(() => {
      streamOptions().onEvent({ data: '{"timestamp":"t1","message":"first"}' });
      streamOptions().onEvent({ data: 'not json' });
      streamOptions().onEvent({ data: '{"message":7}' });
    });

    expect(mocks.logViewerLogs.at(-1)?.map((line) => line.message)).toEqual(['first']);
  });

  it.each(['failed', 'deleting'] as const)(
    'badges the log as ended for a %s deployment even while the stream is open',
    async (status) => {
      mocks.streamSse.mockReturnValue(new Promise(() => {}));
      mocks.useAgentsGetDeploymentLogs.mockReturnValue({
        data: { data: [{ timestamp: '', message: 'boot' }], next_offset: 7 },
        isLoading: false,
      });

      renderView({ deployment: { ...deployment, status } });

      await waitFor(() => expect(streamSse).toHaveBeenCalled());
      act(() => {
        streamOptions().onOpen?.();
      });
      expect(screen.getByTestId('log-viewer')).toHaveAttribute('data-log-status', 'ended');
    }
  );

  it('explains empty logs for a running deployment', async () => {
    mocks.streamSse.mockReturnValue(new Promise(() => {}));

    renderView();

    await waitFor(() => expect(streamSse).toHaveBeenCalled());
    expect(screen.getByTestId('log-viewer')).toHaveTextContent(/may not have started writing/i);
  });

  it('shows the failure reason without actions when a failed deployment has no logs', async () => {
    mocks.streamSse.mockReturnValue(new Promise(() => {}));
    mocks.useAgentsGetDeployment.mockReturnValue({ data: { error: 'Image pull failed' } });

    renderView({ deployment: { ...deployment, status: 'failed' } });

    await waitFor(() => expect(streamSse).toHaveBeenCalled());
    expect(screen.getByText('Deployment failed')).toBeInTheDocument();
    expect(screen.getByText(/no logs are available/i)).toBeInTheDocument();
    expect(screen.getByText('Image pull failed')).toBeInTheDocument();
    expect(screen.queryByTestId('log-viewer')).not.toBeInTheDocument();
    expect(screen.queryByRole('button')).not.toBeInTheDocument();
  });

  it('drops the live badge once the stream gives up, e.g. on a 401', async () => {
    mocks.streamSse.mockImplementation(async (_connect: SseConnect, options: StreamSseOptions) => {
      options.onOpen?.();
      options.onError?.(new Error('SSE request failed: 401'));
    });

    renderView();

    await waitFor(() =>
      expect(screen.getByTestId('log-viewer')).toHaveAttribute('data-log-status', 'none')
    );
  });
});
