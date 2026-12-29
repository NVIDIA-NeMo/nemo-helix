// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { FABRIC_CONFIG_FORMAT } from '@nemo/common/src/utils/agents';
import { handleGenericError } from '@nemo/common/src/utils/logger';
import { agentsCreateSession } from '@nemo/sdk/generated/agents/agent-sessions';
import type { AgentDeployment } from '@nemo/sdk/generated/agents/schema/AgentDeployment';
import { useAgentModelsChatStatus } from '@studio/hooks/useAgentModelsChatStatus';
import { ChatPlaygroundContent } from '@studio/routes/agents/AgentDetailRoute/ChatPlaygroundContent';
import { mockAgentSessions } from '@studio/tests/util/mockAgentSessions';
import { renderRoute, screen, waitFor } from '@studio/tests/util/render';
import userEvent from '@testing-library/user-event';
import type { ComponentProps } from 'react';
import { Link } from 'react-router';

const mocks = vi.hoisted(() => ({ createChatCompletion: vi.fn() }));

vi.mock('@studio/hooks/useAgentModelsChatStatus');
vi.mock('@nemo/common/src/hooks/useChatCompletion', () => ({
  useChatCompletion: () => ({ mutateAsync: mocks.createChatCompletion }),
}));
vi.mock('@nemo/common/src/utils/logger', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@nemo/common/src/utils/logger')>()),
  handleGenericError: vi.fn(),
}));
vi.mock('@nemo/sdk/generated/agents/agent-sessions', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@nemo/sdk/generated/agents/agent-sessions')>();
  return { ...actual, agentsCreateSession: vi.fn(actual.agentsCreateSession) };
});

const renderContent = (props: Partial<ComponentProps<typeof ChatPlaygroundContent>> = {}) =>
  renderRoute(undefined, {
    routes: [
      {
        path: '/',
        element: (
          <>
            <Link to="/elsewhere">Elsewhere</Link>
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
          </>
        ),
      },
      { path: '/elsewhere', element: 'Elsewhere page' },
    ],
  });

const isUnloadBlocked = () => {
  const event = new Event('beforeunload', { cancelable: true });
  window.dispatchEvent(event);
  return event.defaultPrevented;
};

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
    vi.useRealTimers();
    vi.clearAllMocks();
    vi.restoreAllMocks();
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

  it('opens a chat session on the first message, not on load', async () => {
    const user = userEvent.setup({ delay: null });
    const requests = mockAgentSessions();
    mocks.createChatCompletion.mockReturnValue(new Promise(() => {}));
    const { unmount } = renderContent({
      deployment: fabricDeployment(),
      hasHealthyDeployments: true,
    });
    expect(screen.getByRole('textbox', { name: /Task prompt/i })).toBeEnabled();
    unmount();
    renderContent({ deployment: fabricDeployment(), hasHealthyDeployments: true });
    expect(agentsCreateSession).not.toHaveBeenCalled();

    await sendMessage(user);

    await waitFor(() =>
      expect(mocks.createChatCompletion).toHaveBeenCalledWith(sessionHeader('uuid-1'))
    );
    expect(requests.created).toEqual(['deployment-1']);
  });

  it('sends nothing when the user stops while the session is still opening', async () => {
    const user = userEvent.setup({ delay: null });
    let release = () => {};
    const requests = mockAgentSessions({
      createGate: new Promise<void>((resolve) => {
        release = resolve;
      }),
    });
    renderContent({ deployment: fabricDeployment(), hasHealthyDeployments: true });
    await sendMessage(user);
    await waitFor(() => expect(requests.attempts).toHaveLength(1));

    await user.click(screen.getByRole('button', { name: /Reset/i }));
    release();

    await waitFor(() => expect(requests.closed).toEqual(['session-1']));
    expect(mocks.createChatCompletion).not.toHaveBeenCalled();
    expect(handleGenericError).not.toHaveBeenCalled();
  });

  it('drops a session the gateway ended and opens a new one on the next message', async () => {
    const user = userEvent.setup({ delay: null });
    const requests = mockAgentSessions();
    mocks.createChatCompletion.mockRejectedValueOnce(
      gatewayError(409, "Session ID 'agent-session-1' has expired and cannot be invoked.")
    );
    renderContent({ deployment: fabricDeployment(), hasHealthyDeployments: true });

    await sendMessage(user);

    expect(
      await screen.findByText(/Your chat session ended\. Send your message again/)
    ).toBeInTheDocument();
    await waitFor(() => expect(requests.closed).toEqual(['session-1']));
    expect(requests.created).toHaveLength(1);
    expect(handleGenericError).not.toHaveBeenCalled();

    mocks.createChatCompletion.mockReturnValue(new Promise(() => {}));
    await sendMessage(user);
    await waitFor(() =>
      expect(mocks.createChatCompletion).toHaveBeenLastCalledWith(sessionHeader('uuid-2'))
    );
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

  it('closes the session on Reset', async () => {
    const user = userEvent.setup({ delay: null });
    const requests = mockAgentSessions();
    mocks.createChatCompletion.mockRejectedValueOnce(new Error('boom'));
    renderContent({ deployment: fabricDeployment(), hasHealthyDeployments: true });
    await sendMessage(user);
    await waitFor(() => expect(handleGenericError).toHaveBeenCalled());

    await user.click(screen.getByRole('button', { name: /Reset/i }));

    await waitFor(() => expect(requests.closed).toEqual(['session-1']));
    expect(requests.created).toHaveLength(1);
  });

  it('asks before leaving while the agent is running', async () => {
    const user = userEvent.setup({ delay: null });
    mockAgentSessions();
    mocks.createChatCompletion.mockReturnValue(new Promise(() => {}));
    renderContent({ deployment: fabricDeployment(), hasHealthyDeployments: true });
    expect(isUnloadBlocked()).toBe(false);

    await sendMessage(user);
    await waitFor(() => expect(isUnloadBlocked()).toBe(true));
    await user.click(screen.getByRole('link', { name: 'Elsewhere' }));
    expect(await screen.findByText('Leave while the agent is running?')).toBeInTheDocument();

    await user.click(screen.getByRole('button', { name: 'Stay' }));
    await waitFor(() =>
      expect(screen.queryByText('Leave while the agent is running?')).not.toBeInTheDocument()
    );
    expect(screen.queryByText('Elsewhere page')).not.toBeInTheDocument();

    await user.click(screen.getByRole('link', { name: 'Elsewhere' }));
    await user.click(await screen.findByRole('button', { name: 'Leave' }));
    expect(await screen.findByText('Elsewhere page')).toBeInTheDocument();
  });

  it('lets the user leave freely once the agent has answered', async () => {
    const user = userEvent.setup({ delay: null });
    mockAgentSessions();
    mocks.createChatCompletion.mockRejectedValueOnce(new Error('boom'));
    renderContent({ deployment: fabricDeployment(), hasHealthyDeployments: true });

    await sendMessage(user);
    await waitFor(() => expect(handleGenericError).toHaveBeenCalled());
    expect(isUnloadBlocked()).toBe(false);
    await user.click(screen.getByRole('link', { name: 'Elsewhere' }));
    expect(await screen.findByText('Elsewhere page')).toBeInTheDocument();
  });
});
