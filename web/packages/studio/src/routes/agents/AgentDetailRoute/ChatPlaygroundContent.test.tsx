// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import type { AgentDeployment } from '@nemo/sdk/generated/agents/schema/AgentDeployment';
import { MODEL_STATUS_URL } from '@studio/mocks/handlers/agentDeploymentCapabilities';
import { server } from '@studio/mocks/node';
import { ChatPlaygroundContent } from '@studio/routes/agents/AgentDetailRoute/ChatPlaygroundContent';
import { render, screen } from '@studio/tests/util/render';
import { http, HttpResponse } from 'msw';
import type { ComponentProps } from 'react';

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

  it("shows the model's problem when a running deployment's model is unavailable", async () => {
    const message = "Provider 'default/nim' is ERROR: upstream rejected credentials";
    server.use(
      http.get(MODEL_STATUS_URL, () =>
        HttpResponse.json({
          ready: false,
          data: [{ model: 'default/llama', status: 'unavailable', message }],
        })
      )
    );
    renderContent({ deployment: deployment('running'), hasHealthyDeployments: true });

    expect(await screen.findByText(message)).toBeInTheDocument();
    expect(screen.getByText('Chat Unavailable')).toBeInTheDocument();
    expect(screen.getByRole('textbox', { name: /Task prompt/i })).toBeDisabled();
  });

  it('keeps chat enabled when a model status is only unknown', async () => {
    server.use(
      http.get(MODEL_STATUS_URL, () =>
        HttpResponse.json({ ready: true, data: [{ model: 'default/llama', status: 'unknown' }] })
      )
    );
    renderContent({ deployment: deployment('running'), hasHealthyDeployments: true });

    expect(await screen.findByRole('textbox', { name: /Task prompt/i })).toBeEnabled();
    expect(screen.queryByText('Chat Unavailable')).not.toBeInTheDocument();
  });
});
