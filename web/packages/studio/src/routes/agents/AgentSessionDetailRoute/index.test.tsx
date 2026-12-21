// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import type { Trace } from '@nemo/sdk/generated/platform/schema';
import { Breadcrumbs } from '@studio/components/Breadcrumbs';
import { useSessionTrajectories } from '@studio/components/IntakeDetail/useSessionTrajectories';
import { ROUTES } from '@studio/constants/routes';
import { AgentSessionDetailRoute } from '@studio/routes/agents/AgentSessionDetailRoute';
import { getAgentDetailRoute, getAgentSessionRoute } from '@studio/routes/utils';
import { renderRoute, screen } from '@studio/tests/util/render';

vi.mock('@studio/components/IntakeDetail/useSessionTrajectories');

const renderSessionRoute = () =>
  renderRoute(undefined, {
    history: getAgentSessionRoute('ws', 'calc', 'uuid-a'),
    routes: [
      {
        path: ROUTES.workspace.agentSession,
        element: (
          <>
            <Breadcrumbs />
            <AgentSessionDetailRoute />
          </>
        ),
      },
    ],
  });

describe('AgentSessionDetailRoute', () => {
  it("returns to the agent's Traces tab on the Sessions view", async () => {
    vi.mocked(useSessionTrajectories).mockReturnValue({
      isSessionLoading: true,
      isTracesLoading: true,
      trajectories: [{ trace: { id: 'trace-a' } as Trace, spans: [] }],
    } as unknown as ReturnType<typeof useSessionTrajectories>);
    renderSessionRoute();

    expect(await screen.findByRole('link', { name: 'Sessions' })).toHaveAttribute(
      'href',
      `${getAgentDetailRoute('ws', 'calc')}?tab=traces&view=sessions`
    );
    expect(screen.getByRole('link', { name: 'calc' })).toHaveAttribute(
      'href',
      getAgentDetailRoute('ws', 'calc')
    );
  });

  it('explains a session without traces when Intake has no summary', async () => {
    vi.mocked(useSessionTrajectories).mockReturnValue({
      sessionError: { response: { status: 404 } },
      trajectories: [],
    } as unknown as ReturnType<typeof useSessionTrajectories>);
    renderSessionRoute();

    expect(await screen.findByText(/No traces found for this session/)).toBeInTheDocument();
  });
});
