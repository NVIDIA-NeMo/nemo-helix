// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { ToastProvider } from '@nemo/common/src/providers/toast/ToastProvider';
import { TooltipProvider } from '@nvidia/foundations-react-core';
import type { Meta, StoryObj } from '@storybook/react';
import { ROUTES } from '@studio/constants/routes';
import { agentDeploymentCapabilitiesHandlers } from '@studio/mocks/handlers/agentDeploymentCapabilities';
import { PluginContext } from '@studio/plugins/PluginContext';
import { BreadcrumbsProvider } from '@studio/providers/breadcrumbs/BreadcrumbsProvider';
import { AgentsListRoute } from '@studio/routes/agents/AgentsListRoute';
import { getAgentsListRoute } from '@studio/routes/utils';
import { MockWorkspaceProvider } from '@studio/tests/mocks/MockWorkspaceProvider';
import { http, HttpResponse } from 'msw';
import { Route, Routes } from 'react-router';

const WORKSPACE = 'default';

const agent = (
  name: string,
  description: string,
  created_at: string,
  config: object = { workflow: { _type: 'react_agent' } }
) => ({
  name,
  workspace: WORKSPACE,
  description,
  created_at,
  config,
  config_format: 'nat-workflow-v1',
});

const page = (data: unknown[]) =>
  HttpResponse.json({
    data,
    pagination: {
      page: 1,
      page_size: 50,
      current_page_size: data.length,
      total_pages: 1,
      total_results: data.length,
    },
  });

const agentsApi = (tracedNames: readonly string[]) => {
  const agents: ReturnType<typeof agent>[] = [
    agent(
      'calculator-agent',
      'Answers arithmetic questions with an MCP calculator',
      '2026-11-20T10:00:00Z'
    ),
    agent('docs-qa-agent', 'Answers questions about the product docs', '2026-11-24T10:00:00Z'),
    agent('triage-agent', 'Routes support tickets to the right queue', '2026-11-28T10:00:00Z'),
  ];
  return [
    ...agentDeploymentCapabilitiesHandlers,
    http.get('*/apis/intake/v2/workspaces/:workspace/traces', () =>
      HttpResponse.json({
        data: tracedNames.map((agent_name, index) => ({
          trace_id: `t-${index}`,
          root_span_id: `s-${index}`,
          started_at: '2026-11-30T00:00:00Z',
          agent_name,
        })),
      })
    ),
    http.get('*/apis/agents/v2/workspaces/:workspace/agents', () =>
      page([...agents].sort((a, b) => b.created_at.localeCompare(a.created_at)))
    ),
    http.get('*/apis/agents/v2/workspaces/:workspace/agents/:name', ({ params }) => {
      const found = agents.find((item) => item.name === params['name']);
      return found ? HttpResponse.json(found) : new HttpResponse(null, { status: 404 });
    }),
    http.post('*/apis/agents/v2/workspaces/:workspace/agents', async ({ request }) => {
      const body = (await request.json()) as {
        name: string;
        description?: string;
        labels?: Record<string, string>;
      };
      const created = {
        ...agent(body.name, body.description ?? '', new Date().toISOString(), {}),
        labels: body.labels,
      };
      agents.push(created);
      return HttpResponse.json(created);
    }),
    http.get('*/apis/agents/v2/workspaces/:workspace/deployments', () =>
      page([
        {
          name: 'calculator-agent-prod',
          workspace: WORKSPACE,
          agent: 'calculator-agent',
          status: 'running',
          deployment_mode: 'subprocess',
        },
      ])
    ),
  ];
};

const meta: Meta<typeof AgentsListRoute> = {
  title: 'Agents/AgentsListRoute',
  component: AgentsListRoute,
  parameters: { layout: 'fullscreen', router: { initialPath: getAgentsListRoute(WORKSPACE) } },
  decorators: [
    (Story) => (
      <ToastProvider>
        <TooltipProvider>
          <MockWorkspaceProvider>
            <BreadcrumbsProvider>
              <PluginContext.Provider
                value={{
                  plugins: [],
                  installedNames: new Set(['agents']),
                  isLoaded: true,
                  isError: false,
                }}
              >
                <Routes>
                  <Route path={ROUTES.workspace.agentsList} element={<Story />} />
                </Routes>
              </PluginContext.Provider>
            </BreadcrumbsProvider>
          </MockWorkspaceProvider>
        </TooltipProvider>
      </ToastProvider>
    ),
  ],
};

export default meta;

type Story = StoryObj<typeof AgentsListRoute>;

export const WithUnregisteredTracedAgents: Story = {
  parameters: {
    msw: { handlers: agentsApi(['billing-agent', 'research-agent', 'docs-qa-agent']) },
  },
};

export const NoUnregisteredTracedAgents: Story = {
  parameters: {
    msw: { handlers: agentsApi(['docs-qa-agent', 'triage-agent']) },
  },
};
