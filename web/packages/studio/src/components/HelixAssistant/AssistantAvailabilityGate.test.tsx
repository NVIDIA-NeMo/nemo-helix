// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { AssistantAvailabilityGate } from '@studio/components/HelixAssistant/AssistantAvailabilityGate';
import { TestProviders } from '@studio/tests/util/TestProviders';
import { render, screen, waitFor } from '@testing-library/react';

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
