// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

vi.hoisted(() => {
  vi.stubEnv('VITE_FF_OPTIMIZER_ENABLED', 'true');
  vi.stubEnv('VITE_FF_AGENT_INSIGHTS_TAB_ENABLED', 'false');
});

import { getCompassListInsightsQueryKey } from '@nemo/sdk/generated/compass/compass-insights';
import { ROUTES } from '@studio/constants/routes';
import { workspace1 } from '@studio/mocks/entity-store/projects';
import { mockApiUrl } from '@studio/mocks/mockApiUrl';
import { server } from '@studio/mocks/node';
import { AgentDetailRoute } from '@studio/routes/agents/AgentDetailRoute';
import { getAgentDetailRoute } from '@studio/routes/utils';
import { renderRoute, screen } from '@studio/tests/util/render';
import { http, HttpResponse } from 'msw';

describe('AgentDetailRoute insights tab insights list (flag off)', () => {
  it('shows the config panel without requesting an insights list', async () => {
    const listRequest = vi.fn(() =>
      HttpResponse.json({
        data: [],
        pagination: {
          page: 1,
          page_size: 50,
          current_page_size: 0,
          total_pages: 0,
          total_results: 0,
        },
      })
    );
    server.use(http.get(mockApiUrl(getCompassListInsightsQueryKey, ':workspace'), listRequest));

    renderRoute(undefined, {
      history: `${getAgentDetailRoute(workspace1.workspace, 'react-agent')}?tab=insights`,
      routes: [{ path: ROUTES.workspace.agentDetail, element: <AgentDetailRoute /> }],
    });

    expect(await screen.findByRole('button', { name: 'Run analysis now' })).toBeInTheDocument();
    expect(listRequest).not.toHaveBeenCalled();
  });
});
