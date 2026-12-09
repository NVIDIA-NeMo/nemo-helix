// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { ROUTES } from '@studio/constants/routes';
import { workspace1 } from '@studio/mocks/entity-store/projects';
import { server } from '@studio/mocks/node';
import { AgentDetailRoute } from '@studio/routes/agents/AgentDetailRoute';
import { TRACES_ONLY_COPY } from '@studio/routes/agents/AgentDetailRoute/tracesOnly/tracesOnly';
import { getAgentDetailRoute } from '@studio/routes/utils';
import { renderRoute, screen } from '@studio/tests/util/render';
import userEvent from '@testing-library/user-event';
import { http, HttpResponse } from 'msw';

const agentName = 'traces-agent';
const workspace = workspace1.workspace;
const { tabReasons } = TRACES_ONLY_COPY;

const renderDetail = (search = '') =>
  renderRoute(undefined, {
    history: `${getAgentDetailRoute(workspace, agentName)}${search}`,
    routes: [{ path: ROUTES.workspace.agentDetail, element: <AgentDetailRoute /> }],
  });

const mockTracesOnlyAgent = () => {
  server.use(
    http.get('*/apis/agents/v2/workspaces/:workspace/agents/:name', () =>
      HttpResponse.json({
        name: agentName,
        workspace,
        description: '',
        created_at: '2026-04-20T10:00:00Z',
        config: {},
        config_format: 'nemo-agents-spec-v1',
      })
    ),
    http.get('*/apis/agents/v2/workspaces/:workspace/deployments', () =>
      HttpResponse.json({ data: [], total: 0 })
    )
  );
};

const ctaButton = () => screen.findByRole('button', { name: TRACES_ONLY_COPY.ctaLabel });

describe('traces-only agent detail', () => {
  it('replaces Chat and Evaluations with an explanation and an upload CTA', async () => {
    mockTracesOnlyAgent();
    const user = userEvent.setup();
    renderDetail();

    await user.click(await screen.findByRole('tab', { name: 'Chat' }));
    expect(await screen.findByText(tabReasons.chat)).toBeInTheDocument();
    expect(screen.queryByText('No deployments')).not.toBeInTheDocument();
    expect(screen.getByText(TRACES_ONLY_COPY.emptyStateTitle)).toBeInTheDocument();
    expect(screen.queryByRole('textbox', { name: /Task prompt/i })).not.toBeInTheDocument();

    await user.click(screen.getByRole('tab', { name: 'Evaluations' }));
    expect(await screen.findByText(tabReasons.evaluations)).toBeInTheDocument();

    await user.click(await ctaButton());
    expect(await screen.findByDisplayValue(`${agentName}-v2`)).toBeInTheDocument();
  });

  it('leaves a configured agent untouched', async () => {
    const user = userEvent.setup();
    renderDetail();

    await user.click(await screen.findByRole('tab', { name: 'Chat' }));
    expect(await screen.findByRole('textbox', { name: /Task prompt/i })).toBeInTheDocument();
    await user.click(screen.getByRole('tab', { name: 'Evaluations' }));
    expect(await screen.findByRole('button', { name: 'Run Evaluation' })).toBeInTheDocument();

    expect(screen.queryByText(tabReasons.evaluations)).not.toBeInTheDocument();
    expect(
      screen.queryByRole('button', { name: TRACES_ONLY_COPY.ctaLabel })
    ).not.toBeInTheDocument();
  });
});
