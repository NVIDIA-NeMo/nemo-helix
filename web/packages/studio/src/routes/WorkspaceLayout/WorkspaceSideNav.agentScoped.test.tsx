// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

vi.hoisted(() => {
  vi.stubEnv('VITE_FF_OPTIMIZER_ENABLED', 'true');
  vi.stubEnv('VITE_FF_INTAKE_ENABLED', 'true');
  vi.stubEnv('VITE_FF_AGENT_TRACES_TAB_ENABLED', 'true');
  vi.stubEnv('VITE_FF_AGENT_INSIGHTS_TAB_ENABLED', 'true');
});

import { WorkspaceSideNav } from '@studio/routes/WorkspaceLayout/WorkspaceSideNav';
import { renderRoute, screen } from '@studio/tests/util/render';

describe('WorkspaceSideNav with agent-scoped Traces and Insights', () => {
  it('has no workspace-wide Traces or Insights links', () => {
    const element = <WorkspaceSideNav />;
    renderRoute(element, {
      history: '/workspaces/test-workspace/dashboard',
      routes: [{ path: '/workspaces/:workspace/*', element }],
    });

    expect(screen.getByRole('link', { name: 'Experiments' })).toBeInTheDocument();
    expect(screen.queryByRole('link', { name: 'Traces' })).not.toBeInTheDocument();
    expect(screen.queryByRole('link', { name: 'Insights' })).not.toBeInTheDocument();
  });
});
