// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { FABRIC_CONFIG_FORMAT } from '@nemo/common/src/utils/agents';
import { handleGenericError } from '@nemo/common/src/utils/logger';
import type { AgentDeployment } from '@nemo/sdk/generated/agents/schema/AgentDeployment';
import { useAgentModelsChatStatus } from '@studio/hooks/useAgentModelsChatStatus';
import { ChatPlaygroundContent } from '@studio/routes/agents/AgentDetailRoute/ChatPlaygroundContent';
import { mockAgentSessions } from '@studio/tests/util/mockAgentSessions';
import { render, screen, waitFor } from '@studio/tests/util/render';
import userEvent from '@testing-library/user-event';
import type { ComponentProps } from 'react';

const mocks = vi.hoisted(() => ({ createChatCompletion: vi.fn() }));

vi.mock('@studio/hooks/useAgentModelsChatStatus');
vi.mock('@nemo/common/src/hooks/useChatCompletion', () => ({
  useChatCompletion: () => ({ mutateAsync: mocks.createChatCompletion }),
}));
vi.mock('@nemo/common/src/utils/logger', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@nemo/common/src/utils/logger')>()),
  handleGenericError: vi.fn(),
}));

const renderContent = (props: Partial<ComponentProps<typeof ChatPlaygroundContent>> = {}) =>
  render(
    <ChatPlaygroundContent
      workspace="default"
      agentName="react-agent"
      hasHealthyDeployments={false}
      isDeploymentsLoading={false}
      isDeploying={false}
      chatAreaRef={{ current: null }}
      onDeploy={vi.fn()}
      canDeploy
      {...props}
    />
  );

const deployment = (status: AgentDeployment['status']) =>
  ({ name: 'react-agent-dep', agent: 'react-agent', status }) as AgentDeployment;

const fabricDeployment = (status: AgentDeployment['status'] = 'running') =>
  ({
    ...deployment(status),
    id: 'deployment-1',
    config: { config_format: FABRIC_CONFIG_FORMAT },
  }) as AgentDeployment;

const gatewayError = (status: number, detail: string) =>
  Object.assign(new Error(`${status} ${detail}`), { status });

const sendMessage = async (user: ReturnType<typeof userEvent.setup>) => {
  const prompt = screen.getByRole('textbox', { name: /Task prompt/i });
  await waitFor(() => expect(prompt).toBeEnabled());
  await user.type(prompt, 'hello');
  await user.click(screen.getByRole('button', { name: /Submit/i }));
};

const sessionHeader = (sessionUuid: string) =>
  expect.objectContaining({ extraHeaders: { 'X-Nemo-Session-Id': sessionUuid } });

describe('ChatPlaygroundContent', () => {
  beforeEach(() => {
    vi.mocked(useAgentModelsChatStatus).mockReturnValue({ status: 'enabled' });
  });

  afterEach(() => {
    vi.clearAllMocks();
  });

  it('shows Chat Unavailable instead of Ready when no deployment is healthy', () => {
    renderContent();

    expect(screen.getByText('Chat Unavailable')).toBeInTheDocument();
    expect(screen.getAllByText('No healthy deployments available to chat with.')).toHaveLength(2);
    expect(screen.queryByText('Ready')).not.toBeInTheDocument();
  });

  it('points to a running deployment when the selected one is not running', () => {
    renderContent({ deployment: deployment('failed'), hasHealthyDeployments: true });

    expect(screen.getByText('Chat Unavailable')).toBeInTheDocument();
    expect(
      screen.getAllByText('react-agent-dep is failed. Switch to a running deployment to chat.')
    ).toHaveLength(2);
  });

  it('keeps the ready state when the selected deployment is running', () => {
    renderContent({ deployment: deployment('running'), hasHealthyDeployments: true });

    expect(screen.queryByText('Chat Unavailable')).not.toBeInTheDocument();
  });

  it("disables chat with the reason when the running deployment's model is unavailable", () => {
    vi.mocked(useAgentModelsChatStatus).mockReturnValue({
      status: 'disabled',
      reason: 'Provider default/build is ERROR: 401 Unauthorized',
    });

    renderContent({ deployment: deployment('running'), hasHealthyDeployments: true });

    expect(screen.getByText('Chat Unavailable')).toBeInTheDocument();
    expect(
      screen.getByText('Provider default/build is ERROR: 401 Unauthorized')
    ).toBeInTheDocument();
    expect(screen.getByRole('textbox', { name: /Task prompt/i })).toBeDisabled();
  });

  it('opens a chat session for a running Fabric deployment only', async () => {
    const requests = mockAgentSessions();

    const { unmount } = renderContent({
      deployment: fabricDeployment('failed'),
      hasHealthyDeployments: true,
    });
    await new Promise((resolve) => setTimeout(resolve, 50));
    expect(requests.attempts).toEqual([]);
    unmount();

    renderContent({ deployment: fabricDeployment(), hasHealthyDeployments: true });
    await waitFor(() => expect(requests.created).toEqual(['deployment-1']));
  });

  it('disables the composer while the chat session is being opened', () => {
    mockAgentSessions({ createGate: new Promise<void>(() => {}) });

    renderContent({ deployment: fabricDeployment(), hasHealthyDeployments: true });

    expect(screen.getByRole('textbox', { name: /Task prompt/i })).toBeDisabled();
  });

  it('sends the session header and opens a new session when the gateway ends it', async () => {
    const user = userEvent.setup({ delay: null });
    const requests = mockAgentSessions();
    mocks.createChatCompletion.mockRejectedValueOnce(
      gatewayError(409, "Session ID 'agent-session-1' has expired and cannot be invoked.")
    );
    renderContent({ deployment: fabricDeployment(), hasHealthyDeployments: true });

    await sendMessage(user);

    expect(mocks.createChatCompletion).toHaveBeenCalledWith(sessionHeader('uuid-1'));
    expect(
      await screen.findByText(/Your chat session ended\. Send your message again/)
    ).toBeInTheDocument();
    await waitFor(() => expect(requests.created).toHaveLength(2));
    expect(requests.closed).toEqual(['session-1']);
    expect(handleGenericError).not.toHaveBeenCalled();
  });

  it('reports a failure that does not end the session and keeps the session', async () => {
    const user = userEvent.setup({ delay: null });
    const requests = mockAgentSessions();
    const busy = gatewayError(409, "Session ID 'agent-session-1' is being modified concurrently.");
    mocks.createChatCompletion.mockRejectedValueOnce(busy);
    renderContent({ deployment: fabricDeployment(), hasHealthyDeployments: true });

    await sendMessage(user);

    await waitFor(() => expect(handleGenericError).toHaveBeenCalledWith(busy));
    expect(requests.created).toHaveLength(1);
    expect(requests.closed).toEqual([]);
  });

  it('closes the session and opens a new one on Reset', async () => {
    const user = userEvent.setup({ delay: null });
    const requests = mockAgentSessions();
    renderContent({ deployment: fabricDeployment(), hasHealthyDeployments: true });
    await waitFor(() => expect(requests.created).toHaveLength(1));

    await user.click(screen.getByRole('button', { name: /Reset/i }));

    await waitFor(() => expect(requests.closed).toEqual(['session-1']));
    await waitFor(() => expect(requests.created).toHaveLength(2));
  });
});
