// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

vi.hoisted(() => {
  vi.stubEnv('VITE_FF_OPTIMIZER_ENABLED', 'true');
  vi.stubEnv('VITE_FF_AGENT_INSIGHTS_TAB_ENABLED', 'true');
});

import { getCompassListInsightsQueryKey } from '@nemo/sdk/generated/compass/compass-insights';
import { ROUTES } from '@studio/constants/routes';
import { workspace1 } from '@studio/mocks/entity-store/projects';
import { mockInsights } from '@studio/mocks/handlers/insights';
import { mockApiUrl } from '@studio/mocks/mockApiUrl';
import { server } from '@studio/mocks/node';
import { AgentDetailRoute } from '@studio/routes/agents/AgentDetailRoute';
import { getAgentDetailRoute } from '@studio/routes/utils';
import { renderRoute, screen, waitFor } from '@studio/tests/util/render';
import userEvent from '@testing-library/user-event';
import { http, HttpResponse } from 'msw';

const own = { ...mockInsights[0], id: 'ins-own', title: 'Own agent finding', agent: 'react-agent' };
const other = {
  ...mockInsights[0],
  id: 'ins-other',
  title: 'Other agent finding',
  agent: 'other-agent',
};

const agentParams: (string | null)[] = [];

beforeEach(() => {
  agentParams.length = 0;
  server.use(
    http.get(mockApiUrl(getCompassListInsightsQueryKey, ':workspace'), ({ request }) => {
      const agent = new URL(request.url).searchParams.get('agent');
      agentParams.push(agent);
      const data = [own, other].filter((insight) => !agent || insight.agent === agent);
      return HttpResponse.json({
        data,
        pagination: {
          page: 1,
          page_size: 50,
          current_page_size: data.length,
          total_pages: 1,
          total_results: data.length,
        },
      });
    })
  );
});

const renderTab = () =>
  renderRoute(undefined, {
    history: `${getAgentDetailRoute(workspace1.workspace, 'react-agent')}?tab=insights`,
    routes: [
      { path: ROUTES.workspace.agentDetail, element: <AgentDetailRoute /> },
      { path: ROUTES.workspace.optimizerInsight, element: <div>Insight detail page</div> },
    ],
  });

describe('AgentDetailRoute insights tab insights list (flag on)', () => {
  it("lists only the agent's insights, requesting them with the agent param", async () => {
    renderTab();

    await screen.findByText('Own agent finding');
    // Fresh queries: the table re-renders its rows, detaching the element findBy returned.
    expect(screen.getByText('Own agent finding')).toBeInTheDocument();
    expect(screen.queryByText('Other agent finding')).not.toBeInTheDocument();
    expect(agentParams).toContain('react-agent');
    expect(agentParams).not.toContain(null);
  });

  it('keeps the analysis config panel available above the list', async () => {
    renderTab();

    await screen.findByRole('button', { name: 'Run analysis now' });
    await waitFor(() =>
      expect(screen.getByRole('button', { name: 'Run analysis now' })).toBeEnabled()
    );
  });

  it('opens the insight detail route when a row is clicked', async () => {
    const user = userEvent.setup();
    renderTab();

    await screen.findByText('Own agent finding');
    await user.click(screen.getByRole('row', { name: /Own agent finding/ }));

    expect(await screen.findByText('Insight detail page')).toBeInTheDocument();
  });
});
