// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

vi.hoisted(() => {
  vi.stubEnv('VITE_FF_INTAKE_ENABLED', 'false');
  vi.stubEnv('VITE_FF_AGENT_OPTIMIZATIONS_ENABLED', 'true');
});

import { usePageCommands } from '@studio/components/CommandPalette/pageCommands';
import { ROUTES } from '@studio/constants/routes';
import { workspace1 } from '@studio/mocks/entity-store/projects';
import { server } from '@studio/mocks/node';
import { AgentDetailRoute } from '@studio/routes/agents/AgentDetailRoute';
import { getAgentDetailRoute } from '@studio/routes/utils';
import { renderRoute, screen } from '@studio/tests/util/render';
import { waitFor } from '@testing-library/react';
import { http, HttpResponse } from 'msw';

vi.mock('@studio/components/CommandPalette/pageCommands', () => ({ usePageCommands: vi.fn() }));

const agentName = 'react-agent';
const workspace = workspace1.workspace;

// The route also registers its tabs, so take the latest call that holds the agent's actions.
const enabledIds = () =>
  (
    vi
      .mocked(usePageCommands)
      .mock.calls.map(([actions]) => actions)
      .findLast((actions) => actions.some((action) => action.id === 'agent.config')) ?? []
  )
    .filter((action) => action.enabled !== false)
    .map((action) => action.id);

const renderDetail = () =>
  renderRoute(undefined, {
    history: getAgentDetailRoute(workspace, agentName),
    routes: [{ path: ROUTES.workspace.agentDetail, element: <AgentDetailRoute /> }],
  });

describe('AgentDetailRoute palette commands', () => {
  it('offers Optimize for an agent with a config', async () => {
    renderDetail();
    await screen.findByRole('tab', { name: 'Overview' });

    await waitFor(() => expect(enabledIds()).toContain('agent.optimize'));
  });

  it("doesn't offer Optimize for a traces-only agent, like the header button", async () => {
    server.use(
      http.get('*/apis/agents/v2/workspaces/:workspace/agents/:name', () =>
        HttpResponse.json({ id: 'agent-1', name: agentName, workspace, config: {} })
      )
    );
    renderDetail();
    await screen.findByRole('tab', { name: 'Overview' });

    await waitFor(() => expect(enabledIds()).toContain('agent.copy-id'));
    expect(enabledIds()).not.toContain('agent.optimize');
  });

  it("doesn't offer Import traces while intake is off", async () => {
    renderDetail();
    await screen.findByRole('tab', { name: 'Overview' });

    await waitFor(() => expect(enabledIds()).toContain('agent.optimize'));
    expect(enabledIds()).not.toContain('agent.import-traces');
  });
});
