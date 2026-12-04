// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import type { AgentDeployment } from '@nemo/sdk/generated/agents/schema/AgentDeployment';
import { useAgentChatSession } from '@studio/api/agents/useAgentChatSession';
import { useAgentModelsChatStatus } from '@studio/hooks/useAgentModelsChatStatus';
import { ChatPlaygroundContent } from '@studio/routes/agents/AgentDetailRoute/ChatPlaygroundContent';
import { render, screen } from '@studio/tests/util/render';
import type { ComponentProps } from 'react';

vi.mock('@studio/hooks/useAgentModelsChatStatus');
vi.mock('@studio/api/agents/useAgentChatSession');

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

describe('ChatPlaygroundContent', () => {
  beforeEach(() => {
    vi.mocked(useAgentModelsChatStatus).mockReturnValue({ status: 'enabled' });
    vi.mocked(useAgentChatSession).mockReturnValue({
      isPending: false,
      resetSession: vi.fn(),
      recoverFromError: vi.fn(() => false),
    });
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

  it('opens the chat session for the running deployment only', () => {
    renderContent({ deployment: deployment('failed'), hasHealthyDeployments: true });
    expect(useAgentChatSession).toHaveBeenLastCalledWith('default', undefined);

    const running = deployment('running');
    renderContent({ deployment: running, hasHealthyDeployments: true });
    expect(useAgentChatSession).toHaveBeenLastCalledWith('default', running);
  });

  it('disables the composer while the chat session is being opened', () => {
    vi.mocked(useAgentChatSession).mockReturnValue({
      isPending: true,
      resetSession: vi.fn(),
      recoverFromError: vi.fn(() => false),
    });

    renderContent({ deployment: deployment('running'), hasHealthyDeployments: true });

    expect(screen.getByRole('textbox', { name: /Task prompt/i })).toBeDisabled();
  });
});
