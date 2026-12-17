// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { AssistantAvailabilityGate } from '@studio/components/HelixAssistant/AssistantAvailabilityGate';
import { TestProviders } from '@studio/tests/util/TestProviders';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { act, render, screen, waitFor } from '@testing-library/react';

const mocks = vi.hoisted(() => ({ getAssistantStatus: vi.fn() }));

vi.mock('@studio/routes/agents/AssistantChatRoute/api', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@studio/routes/agents/AssistantChatRoute/api')>()),
  getAssistantStatus: mocks.getAssistantStatus,
}));

const renderGate = (workspace = 'default') =>
  render(
    <TestProviders>
      <AssistantAvailabilityGate workspace={workspace}>
        <div data-testid="launcher" />
      </AssistantAvailabilityGate>
    </TestProviders>
  );

describe('AssistantAvailabilityGate', () => {
  beforeEach(() => {
    mocks.getAssistantStatus.mockReset();
  });

  it('renders its children once the assistant has a running deployment', async () => {
    mocks.getAssistantStatus.mockResolvedValue(true);

    renderGate();

    expect(await screen.findByTestId('launcher')).toBeInTheDocument();
  });

  it('renders nothing while the check is still loading', () => {
    mocks.getAssistantStatus.mockReturnValue(new Promise(() => {}));

    renderGate();

    expect(screen.queryByTestId('launcher')).not.toBeInTheDocument();
  });

  it('renders nothing when the assistant has no running deployment', async () => {
    mocks.getAssistantStatus.mockResolvedValue(false);

    renderGate();

    await waitFor(() => expect(mocks.getAssistantStatus).toHaveBeenCalled());
    expect(screen.queryByTestId('launcher')).not.toBeInTheDocument();
  });

  it('renders nothing when the check fails', async () => {
    mocks.getAssistantStatus.mockRejectedValue(new Error('platform down'));

    renderGate();

    await waitFor(() => expect(mocks.getAssistantStatus).toHaveBeenCalled());
    expect(screen.queryByTestId('launcher')).not.toBeInTheDocument();
  });

  it('keeps a confirmed answer when the gate unmounts, so coming back does not re-ask', async () => {
    mocks.getAssistantStatus.mockResolvedValue(true);
    // Inactive queries are collected immediately unless the gate opts out.
    const queryClient = new QueryClient({
      defaultOptions: { queries: { gcTime: 0, retry: false } },
    });
    const tree = (
      <QueryClientProvider client={queryClient}>
        <AssistantAvailabilityGate workspace="team-a">
          <div data-testid="launcher" />
        </AssistantAvailabilityGate>
      </QueryClientProvider>
    );

    const view = render(tree);
    await screen.findByTestId('launcher');
    view.unmount();
    // Let the (disabled) garbage-collection timer run.
    await new Promise((resolve) => setTimeout(resolve, 20));
    render(tree);

    expect(await screen.findByTestId('launcher')).toBeInTheDocument();
    expect(mocks.getAssistantStatus).toHaveBeenCalledTimes(1);
  });

  describe('re-checking', () => {
    beforeEach(() => {
      vi.useFakeTimers({ shouldAdvanceTime: true });
    });
    afterEach(() => {
      vi.useRealTimers();
    });

    it('shows the launcher once a later check finds the assistant running', async () => {
      mocks.getAssistantStatus.mockResolvedValueOnce(false).mockResolvedValue(true);

      renderGate();
      await waitFor(() => expect(mocks.getAssistantStatus).toHaveBeenCalledTimes(1));
      expect(screen.queryByTestId('launcher')).not.toBeInTheDocument();

      await act(async () => {
        await vi.advanceTimersByTimeAsync(60_000);
      });

      expect(await screen.findByTestId('launcher')).toBeInTheDocument();
    });

    it('recovers after a transient failure', async () => {
      mocks.getAssistantStatus.mockRejectedValueOnce(new Error('blip')).mockResolvedValue(true);

      renderGate();
      await waitFor(() => expect(mocks.getAssistantStatus).toHaveBeenCalledTimes(1));
      expect(screen.queryByTestId('launcher')).not.toBeInTheDocument();

      await act(async () => {
        await vi.advanceTimersByTimeAsync(60_000);
      });

      expect(await screen.findByTestId('launcher')).toBeInTheDocument();
    });

    it('stops re-checking once the assistant is confirmed running', async () => {
      mocks.getAssistantStatus.mockResolvedValue(true);

      renderGate();
      await screen.findByTestId('launcher');
      await act(async () => {
        await vi.advanceTimersByTimeAsync(5 * 60_000);
      });

      expect(mocks.getAssistantStatus).toHaveBeenCalledTimes(1);
      expect(screen.getByTestId('launcher')).toBeInTheDocument();
    });
  });

  it('checks the workspace it was given, once', async () => {
    mocks.getAssistantStatus.mockResolvedValue(true);

    const { rerender } = renderGate('team-a');
    await screen.findByTestId('launcher');
    rerender(
      <TestProviders>
        <AssistantAvailabilityGate workspace="team-a">
          <div data-testid="launcher" />
        </AssistantAvailabilityGate>
      </TestProviders>
    );

    expect(mocks.getAssistantStatus).toHaveBeenCalledTimes(1);
    expect(mocks.getAssistantStatus).toHaveBeenCalledWith('team-a');
  });
});
