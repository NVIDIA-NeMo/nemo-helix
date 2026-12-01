// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { ToastProvider } from '@nemo/common/src/providers/toast/ToastProvider';
import { PageHeader, Stack } from '@nvidia/foundations-react-core';
import type { Meta, StoryObj } from '@storybook/react';
import { UnregisteredTracedAgentsBanner } from '@studio/routes/agents/AgentsListRoute/UnregisteredTracedAgentsBanner';
import { http, HttpResponse } from 'msw';

const tracesApi = (tracedNames: readonly string[]) => {
  const registered = new Set<string>();
  return [
    http.get('*/apis/intake/v2/workspaces/:workspace/traces', () =>
      HttpResponse.json({
        data: tracedNames.map((agent_name, index) => ({
          trace_id: `t-${index}`,
          root_span_id: `s-${index}`,
          started_at: '2026-01-01T00:00:00Z',
          agent_name,
        })),
      })
    ),
    http.get('*/apis/agents/v2/workspaces/:workspace/agents/:name', ({ params }) => {
      const name = String(params['name']);
      return registered.has(name)
        ? HttpResponse.json({ name })
        : new HttpResponse(null, { status: 404 });
    }),
    http.post('*/apis/agents/v2/workspaces/:workspace/agents', async ({ request }) => {
      const body = (await request.json()) as { name: string };
      registered.add(body.name);
      return HttpResponse.json(body);
    }),
  ];
};

const meta: Meta<typeof UnregisteredTracedAgentsBanner> = {
  title: 'Agents/UnregisteredTracedAgentsBanner',
  component: UnregisteredTracedAgentsBanner,
  args: { workspace: 'default' },
  decorators: [
    (Story) => (
      <ToastProvider>
        <Stack gap="density-2xl" padding="density-2xl">
          <PageHeader
            className="p-0"
            slotHeading="Agents"
            slotDescription="View and manage AI agents and their deployments."
          />
          <Story />
        </Stack>
      </ToastProvider>
    ),
  ],
};

export default meta;

type Story = StoryObj<typeof UnregisteredTracedAgentsBanner>;

export const OneAgent: Story = {
  parameters: { msw: { handlers: tracesApi(['billing-agent']) } },
};

export const SeveralAgents: Story = {
  parameters: {
    msw: { handlers: tracesApi(['billing-agent', 'research-agent', 'support-agent']) },
  },
};
