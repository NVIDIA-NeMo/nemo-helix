// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

vi.hoisted(() => {
  vi.stubEnv('VITE_FF_OPTIMIZER_ENABLED', 'true');
  vi.stubEnv('VITE_FF_INTAKE_ENABLED', 'true');
  vi.stubEnv('VITE_FF_AGENT_TRACES_TAB_ENABLED', 'true');
  vi.stubEnv('VITE_FF_AGENT_INSIGHTS_TAB_ENABLED', 'true');
});

import { intakeRoutes } from '@studio/routes/groups/intakeRoutes';
import { optimizerRoutes } from '@studio/routes/groups/optimizerRoutes';
import { renderRoute, screen } from '@studio/tests/util/render';
import { Outlet } from 'react-router';

vi.mock('@studio/routes/IntakeLayout', () => ({
  IntakeLayout: () => (
    <div>
      Intake layout <Outlet />
    </div>
  ),
}));
vi.mock('@studio/components/IntakeLists/IntakeTracesTable', () => ({
  IntakeTracesTable: () => <div>Traces list page</div>,
}));
vi.mock('@studio/components/IntakeLists/IntakeSpansTable', () => ({
  IntakeSpansTable: () => <div>Spans list page</div>,
}));
vi.mock('@studio/routes/IntakeSessionDetailRoute', () => ({
  IntakeSessionDetailRoute: () => <div>Session detail page</div>,
}));
vi.mock('@studio/routes/optimizer/OptimizerRoute', () => ({
  OptimizerRoute: () => <div>Insights list page</div>,
}));
vi.mock('@studio/routes/optimizer/OptimizerInsightRoute', () => ({
  OptimizerInsightRoute: () => <div>Insight detail page</div>,
}));

const renderAt = (path: string) =>
  renderRoute(undefined, {
    history: `/workspaces/ws${path}`,
    routes: [...intakeRoutes, ...optimizerRoutes, { path: '*', element: <div>No match page</div> }],
  });

describe('workspace-wide Traces and Insights routes with agent-scoped flags on', () => {
  it.each(['/intake/traces', '/intake/spans', '/optimizer'])(
    'does not resolve the list page %s',
    async (path) => {
      renderAt(path);

      expect(await screen.findByText('No match page')).toBeInTheDocument();
      expect(screen.queryByText(/list page/)).not.toBeInTheDocument();
    }
  );

  it('still resolves the session detail route', async () => {
    renderAt('/intake/sessions/s1');

    expect(await screen.findByText('Session detail page')).toBeInTheDocument();
  });

  it('still resolves the insight detail route', async () => {
    renderAt('/optimizer/i1');

    expect(await screen.findByText('Insight detail page')).toBeInTheDocument();
  });
});
