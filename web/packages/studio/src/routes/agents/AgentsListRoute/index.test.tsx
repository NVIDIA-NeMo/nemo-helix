// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { ROUTES } from '@studio/constants/routes';
import { workspace1 } from '@studio/mocks/entity-store/projects';
import { server } from '@studio/mocks/node';
import { PluginContext } from '@studio/plugins/PluginContext';
import { AgentsListRoute } from '@studio/routes/agents/AgentsListRoute';
import { TRACED_AGENT_DESCRIPTION } from '@studio/routes/agents/AgentsListRoute/tracedAgentRegistration';
import { getAgentsListRoute } from '@studio/routes/utils';
import { LOCATION_DISPLAY_TEST_ID } from '@studio/tests/util/constants';
import { LocationDisplay } from '@studio/tests/util/LocationDisplay';
import { renderRoute, screen, waitFor } from '@studio/tests/util/render';
import { within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { http, HttpResponse } from 'msw';
import { Link } from 'react-router';

const workspace = workspace1.workspace;

const renderAgentsList = (history: string) =>
  renderRoute(undefined, {
    history,
    routes: [
      {
        path: ROUTES.workspace.agentsList,
        element: (
          <PluginContext.Provider
            value={{
              plugins: [],
              installedNames: new Set(['agents']),
              isLoaded: true,
              isError: false,
            }}
          >
            <AgentsListRoute />
            <LocationDisplay />
            <Link to={getAgentsListRoute(workspace, { register: 'github' })}>Import link</Link>
          </PluginContext.Provider>
        ),
      },
    ],
  });

describe('AgentsListRoute register deep link', () => {
  it('opens the register modal on the requested tab, then drops the param', async () => {
    renderAgentsList(getAgentsListRoute(workspace, { register: 'github' }));

    const dialog = await screen.findByRole('dialog', { name: /Register an agent/ });

    expect(
      within(dialog).getByRole('tab', { name: 'Register from GitHub', selected: true })
    ).toBeInTheDocument();
    await waitFor(() =>
      expect(screen.getByTestId(LOCATION_DISPLAY_TEST_ID)).toHaveTextContent(
        new RegExp(`^${getAgentsListRoute(workspace)}$`)
      )
    );
  });

  it('opens Register Agent on the upload tab after a deep-linked open is closed', async () => {
    const user = userEvent.setup();
    renderAgentsList(getAgentsListRoute(workspace, { register: 'github' }));

    const dialog = await screen.findByRole('dialog', { name: /Register an agent/ });
    await user.click(within(dialog).getByRole('button', { name: 'Cancel' }));
    await waitFor(() =>
      expect(screen.queryByRole('dialog', { name: /Register an agent/ })).not.toBeInTheDocument()
    );

    await user.click(screen.getByRole('button', { name: 'Register Agent' }));

    const reopened = await screen.findByRole('dialog', { name: /Register an agent/ });
    expect(
      within(reopened).getByRole('tab', { name: 'Register with code upload', selected: true })
    ).toBeInTheDocument();
  });

  it('keeps other search params when it drops its own', async () => {
    renderAgentsList(`${getAgentsListRoute(workspace)}?register=github&view=grid`);

    await screen.findByRole('dialog', { name: /Register an agent/ });
    await waitFor(() =>
      expect(screen.getByTestId(LOCATION_DISPLAY_TEST_ID)).toHaveTextContent(
        `${getAgentsListRoute(workspace)}?view=grid`
      )
    );
  });

  it('opens on the requested tab when the link is followed from the agents list', async () => {
    const user = userEvent.setup();
    renderAgentsList(getAgentsListRoute(workspace));

    await user.click(await screen.findByRole('link', { name: 'Import link' }));

    const dialog = await screen.findByRole('dialog', { name: /Register an agent/ });
    expect(
      within(dialog).getByRole('tab', { name: 'Register from GitHub', selected: true })
    ).toBeInTheDocument();
  });

  it('ignores a tab it does not know', async () => {
    renderAgentsList(`${getAgentsListRoute(workspace)}?register=nonsense`);

    expect(await screen.findByRole('button', { name: 'Register Agent' })).toBeInTheDocument();
    expect(screen.queryByRole('dialog', { name: /Register an agent/ })).not.toBeInTheDocument();
  });
});

describe('AgentsListRoute unregistered traced agents banner', () => {
  const registered: { name?: string; config?: unknown }[] = [];

  const mockTraces = (
    agentNames: (string | { name: string; version: string } | undefined)[],
    alreadyRegistered: string[] = [],
    failedLookups: string[] = []
  ) => {
    registered.length = 0;
    server.use(
      http.get('*/apis/intake/v2/workspaces/:workspace/traces', () =>
        HttpResponse.json({
          data: agentNames.map((agent, index) => ({
            trace_id: `t-${index}`,
            root_span_id: `s-${index}`,
            started_at: '2026-01-01T00:00:00Z',
            ...(typeof agent === 'string' ? { agent_name: agent } : {}),
            ...(typeof agent === 'object'
              ? { agent_name: agent.name, agent_version: agent.version }
              : {}),
          })),
        })
      ),
      http.get('*/apis/agents/v2/workspaces/:workspace/agents/:name', ({ params }) => {
        const name = String(params['name']);
        if (failedLookups.includes(name)) {
          return new HttpResponse(null, { status: 500 });
        }
        return alreadyRegistered.includes(name) || registered.some((agent) => agent.name === name)
          ? HttpResponse.json({ name, workspace })
          : new HttpResponse(null, { status: 404 });
      }),
      http.post('*/apis/agents/v2/workspaces/:workspace/agents', async ({ request }) => {
        const body = (await request.json()) as { name?: string; config?: unknown };
        registered.push(body);
        return HttpResponse.json({ ...body, workspace });
      })
    );
  };

  it('names each distinct unregistered agent seen in traces', async () => {
    mockTraces(['billing-agent', 'billing-agent', 'research-agent', undefined]);
    renderAgentsList(getAgentsListRoute(workspace));

    expect(
      await screen.findByText(
        "2 agents are sending traces but aren't registered: billing-agent, research-agent."
      )
    ).toBeInTheDocument();
  });

  it('leaves out agents that are registered or could not be checked', async () => {
    mockTraces(
      ['billing-agent', 'research-agent', 'support-agent'],
      ['research-agent'],
      ['support-agent']
    );
    renderAgentsList(getAgentsListRoute(workspace));

    expect(
      await screen.findByText("billing-agent is sending traces but isn't registered.")
    ).toBeInTheDocument();
  });

  it('shows nothing when every traced agent is registered', async () => {
    mockTraces(['research-agent'], ['research-agent']);
    renderAgentsList(getAgentsListRoute(workspace));

    expect(await screen.findByRole('button', { name: 'Register Agent' })).toBeInTheDocument();
    await waitFor(() => expect(screen.queryByText(/sending traces/)).not.toBeInTheDocument());
  });

  it('registers every listed agent without a config, marked as coming from traces, then hides', async () => {
    const user = userEvent.setup();
    mockTraces(['billing-agent', 'research-agent']);
    renderAgentsList(getAgentsListRoute(workspace));

    await user.click(await screen.findByRole('button', { name: 'Register all' }));

    await waitFor(() => expect(registered).toHaveLength(2));
    expect(registered).toEqual(
      expect.arrayContaining([
        {
          name: 'billing-agent',
          description: TRACED_AGENT_DESCRIPTION,
          labels: { source: 'traces' },
          config: {},
        },
        {
          name: 'research-agent',
          description: TRACED_AGENT_DESCRIPTION,
          labels: { source: 'traces' },
          config: {},
        },
      ])
    );
    await waitFor(() => expect(screen.queryByText(/sending traces/)).not.toBeInTheDocument());
  });

  it('labels each agent with the version on its latest trace, skipping one the platform would reject', async () => {
    const user = userEvent.setup();
    mockTraces([
      { name: 'billing-agent', version: '2.1.0' },
      { name: 'billing-agent', version: '2.0.0' },
      { name: 'research-agent', version: 'build #7' },
    ]);
    renderAgentsList(getAgentsListRoute(workspace));

    await user.click(await screen.findByRole('button', { name: 'Register all' }));

    await waitFor(() => expect(registered).toHaveLength(2));
    expect(registered).toEqual(
      expect.arrayContaining([
        expect.objectContaining({
          name: 'billing-agent',
          labels: { source: 'traces', 'agent-version': '2.1.0' },
        }),
        expect.objectContaining({ name: 'research-agent', labels: { source: 'traces' } }),
      ])
    );
  });

  it('stays hidden once dismissed', async () => {
    const user = userEvent.setup();
    mockTraces(['billing-agent']);
    renderAgentsList(getAgentsListRoute(workspace));

    await screen.findByText(/sending traces/);
    await user.click(screen.getByRole('button', { name: 'Dismiss' }));

    expect(screen.queryByText(/sending traces/)).not.toBeInTheDocument();
  });
});
