// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { PLATFORM_BASE_URL } from '@studio/constants/environment';
import { ROUTES } from '@studio/constants/routes';
import { server } from '@studio/mocks/node';
import { AgentMonitorRoute } from '@studio/routes/agents/AgentMonitorRoute';
import { renderRoute } from '@studio/tests/util/render';
import { screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { delay, http, HttpResponse } from 'msw';

const AGENTS_URL = `${PLATFORM_BASE_URL}/apis/agents/v2/workspaces/:workspace/agents`;
const FILES_URL = `${PLATFORM_BASE_URL}/apis/files/v2/workspaces/:workspace/filesets/:name/files`;

const renderMonitor = () =>
  renderRoute(undefined, {
    history: '/workspaces/default/agents/monitor',
    routes: [{ path: ROUTES.workspace.agentMonitor, element: <AgentMonitorRoute /> }],
  });

const openAgentFilter = async () => {
  await userEvent.click(await screen.findByRole('combobox', { name: 'Filter by agent' }));
  return screen.findByRole('listbox', { name: 'Filter by agent' });
};

describe('AgentMonitorRoute', () => {
  beforeEach(() => {
    // A workspace without telemetry keeps the page to the agent filter.
    server.use(http.get(FILES_URL, () => new HttpResponse(null, { status: 404 })));
  });

  it('shows the loading row in the agent filter while agents load', async () => {
    server.use(
      http.get(AGENTS_URL, async () => {
        await delay('infinite');
        return HttpResponse.json({});
      })
    );
    renderMonitor();

    const listbox = await openAgentFilter();

    expect(listbox).toHaveAttribute('aria-busy', 'true');
    expect(screen.getAllByText('Loading agents…')).not.toHaveLength(0);
  });

  it('keeps the loading row while telemetry agents are still loading', async () => {
    server.use(
      http.get(FILES_URL, async () => {
        await delay('infinite');
        return HttpResponse.json({});
      })
    );
    renderMonitor();

    const listbox = await openAgentFilter();

    expect(await screen.findByRole('option', { name: 'react-agent' })).toBeInTheDocument();
    expect(listbox).toHaveAttribute('aria-busy', 'true');
  });

  it('lists the agents once they load', async () => {
    renderMonitor();

    const listbox = await openAgentFilter();

    expect(await screen.findByRole('option', { name: 'react-agent' })).toBeInTheDocument();
    await waitFor(() => expect(listbox).not.toHaveAttribute('aria-busy', 'true'));
  });
});
