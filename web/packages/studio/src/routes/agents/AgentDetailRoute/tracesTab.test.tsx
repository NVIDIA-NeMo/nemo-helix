// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

vi.hoisted(() => {
  vi.stubEnv('VITE_FF_INTAKE_ENABLED', 'true');
  vi.stubEnv('VITE_FF_OPTIMIZER_ENABLED', 'true');
  vi.stubEnv('VITE_FF_AGENT_TRACES_TAB_ENABLED', 'true');
});

import { ROUTES } from '@studio/constants/routes';
import { workspace1 } from '@studio/mocks/entity-store/projects';
import { AgentDetailRoute } from '@studio/routes/agents/AgentDetailRoute';
import { getAgentDetailRoute } from '@studio/routes/utils';
import { renderRoute, screen } from '@studio/tests/util/render';

const renderDetail = (search = '') =>
  renderRoute(undefined, {
    history: `${getAgentDetailRoute(workspace1.workspace, 'react-agent')}${search}`,
    routes: [{ path: ROUTES.workspace.agentDetail, element: <AgentDetailRoute /> }],
  });

describe('AgentDetailRoute traces tab', () => {
  // Tab-order scaffolding; prune once the tab is covered by behaviour tests.
  it('places Traces after Chat', async () => {
    renderDetail();

    await screen.findByRole('tab', { name: 'Overview' });
    const order = ['Overview', 'Chat', 'Traces', 'Evaluations', 'Insights'];
    const tabs = screen.getAllByRole('tab');
    const positions = order.map((name) => tabs.indexOf(screen.getByRole('tab', { name })));
    expect(positions).toEqual([...positions].sort((x, y) => x - y));
  });

  it('opens on the traces tab from a ?tab=traces link', async () => {
    renderDetail('?tab=traces');

    expect(await screen.findByRole('tab', { name: 'Traces' })).toHaveAttribute(
      'aria-selected',
      'true'
    );
  });
});
