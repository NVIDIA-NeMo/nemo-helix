// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

vi.hoisted(() => {
  vi.stubEnv('VITE_FF_OPTIMIZER_ENABLED', 'true');
  vi.stubEnv('VITE_FF_INTAKE_ENABLED', 'true');
  vi.stubEnv('VITE_FF_AGENT_TRACES_TAB_ENABLED', 'true');
  vi.stubEnv('VITE_FF_AGENT_INSIGHTS_TAB_ENABLED', 'true');
});

import { getCompassGetInsightQueryKey } from '@nemo/sdk/generated/compass/compass-insights';
import type { Insight } from '@nemo/sdk/generated/compass/schema';
import { getListExperimentsQueryKey } from '@nemo/sdk/generated/platform/experiments';
import { ROUTES } from '@studio/constants/routes';
import { mockApiUrl } from '@studio/mocks/mockApiUrl';
import { server } from '@studio/mocks/node';
import { useBreadcrumbs } from '@studio/providers/breadcrumbs/useBreadcrumbs';
import { OptimizerInsightRoute } from '@studio/routes/optimizer/OptimizerInsightRoute';
import { getAgentDetailRoute, getOptimizerInsightRoute } from '@studio/routes/utils';
import { renderRoute, screen } from '@studio/tests/util/render';
import { http, HttpResponse } from 'msw';

const WORKSPACE = 'workspace-a';
const INSIGHT_ID = 'insight-a';

const insight: Insight = {
  id: INSIGHT_ID,
  entity_id: INSIGHT_ID,
  parent: `ws-${WORKSPACE}`,
  db_version: 1,
  name: INSIGHT_ID,
  workspace: WORKSPACE,
  title: 'Slow responses',
  description: 'The agent responds too slowly.',
  agent: 'research-agent',
  status: 'open',
  evidence: [],
  created_at: '2026-07-19T12:00:00Z',
  created_by: 'user@example.com',
  updated_at: '2026-07-19T12:00:00Z',
  updated_by: 'user@example.com',
};

/** Renders the breadcrumbs the route registers, as links. */
const BreadcrumbLinks = () => {
  const { breadcrumbs } = useBreadcrumbs();
  return (
    <nav>
      {breadcrumbs.map((item) =>
        item.href ? (
          <a key={item.href} href={item.href}>
            {item.slotLabel}
          </a>
        ) : null
      )}
    </nav>
  );
};

describe('OptimizerInsightRoute with agent-scoped Insights', () => {
  it("points the Insights breadcrumb at the insight's agent Insights tab", async () => {
    server.use(
      http.get(mockApiUrl(getCompassGetInsightQueryKey, ':workspace', ':insightId'), () =>
        HttpResponse.json(insight)
      ),
      http.get(mockApiUrl(getListExperimentsQueryKey, ':workspace'), () =>
        HttpResponse.json({
          data: [],
          pagination: {
            page: 1,
            page_size: 10,
            current_page_size: 0,
            total_pages: 0,
            total_results: 0,
          },
        })
      )
    );

    renderRoute(undefined, {
      history: getOptimizerInsightRoute(WORKSPACE, INSIGHT_ID),
      routes: [
        {
          path: ROUTES.workspace.optimizerInsight,
          element: (
            <>
              <BreadcrumbLinks />
              <OptimizerInsightRoute />
            </>
          ),
        },
      ],
    });

    expect(await screen.findByRole('link', { name: 'Insights' })).toHaveAttribute(
      'href',
      `${getAgentDetailRoute(WORKSPACE, insight.agent!)}?tab=insights`
    );
  });
});
