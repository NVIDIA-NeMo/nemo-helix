// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import type { AgentDeployment } from '@nemo/sdk/generated/agents/schema';
import { AgentRuntimePanel } from '@studio/routes/agents/AgentDetailRoute/AgentRuntimePanel';
import { render, screen } from '@testing-library/react';

describe('AgentRuntimePanel', () => {
  it('details how the selected deployment runs without repeating the header', () => {
    render(
      <AgentRuntimePanel
        workspace="default"
        deployment={
          {
            name: 'weather-dep',
            status: 'failed',
            deployment_mode: 'docker',
            spec_revision: '0123456789abcdef0123456789abcdef01234567',
            error: 'Health check timed out after 120s.',
            workspace: 'default',
            environment: 'default/teams-top',
            config: {
              models: { default: { model: 'default/deployed' } },
            } as AgentDeployment['config'],
          } as AgentDeployment
        }
        agentModelNames={['nvidia/edited']}
      />
    );

    expect(screen.getByRole('region', { name: 'Details' })).toBeInTheDocument();
    expect(screen.queryByText('weather-dep')).not.toBeInTheDocument();
    expect(screen.queryByText('Failed')).not.toBeInTheDocument();
    expect(screen.getByText('docker')).toBeInTheDocument();
    expect(screen.getByText('0123456')).toBeInTheDocument();
    expect(screen.getByText('Health check timed out after 120s.')).toBeInTheDocument();
    expect(screen.getByText('deployed')).toBeInTheDocument();
    expect(screen.queryByText('nvidia/edited')).not.toBeInTheDocument();
    expect(screen.getByText('teams-top')).toBeInTheDocument();
  });

  it('says when a deployment runs without an environment', () => {
    render(
      <AgentRuntimePanel
        workspace="default"
        deployment={{ name: 'dep' } as AgentDeployment}
        agentModelNames={[]}
      />
    );

    expect(screen.getByText('Environment')).toBeInTheDocument();
    expect(screen.getByText('None')).toBeInTheDocument();
  });

  it("lists the agent's models without a deployment", () => {
    render(<AgentRuntimePanel workspace="default" agentModelNames={['nvidia/nemotron']} />);

    expect(screen.getByText('nvidia/nemotron')).toBeInTheDocument();
    expect(screen.queryByText('Mode')).not.toBeInTheDocument();
  });
});
