// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

vi.hoisted(() => {
  vi.stubEnv('VITE_FF_INTAKE_ENABLED', 'true');
});

import type { Trace } from '@nemo/sdk/generated/platform/schema';
import { SessionDetailView } from '@studio/components/IntakeDetail/SessionDetailView';
import { useSessionTrajectories } from '@studio/components/IntakeDetail/useSessionTrajectories';
import { useBreadcrumbs } from '@studio/providers/breadcrumbs/useBreadcrumbs';
import { getAgentDetailRoute, getAgentsListRoute } from '@studio/routes/utils';
import { renderRoute, screen } from '@studio/tests/util/render';

vi.mock('@studio/components/IntakeDetail/useSessionTrajectories');

const WORKSPACE = 'workspace-a';
const SESSION_ID = 'session-a';

/** Only the loading branch renders, which is all the breadcrumb needs. */
const mockTraces = (agentName?: string) => {
  const trace = { id: 'trace-a', session_id: SESSION_ID, workspace: WORKSPACE } as Trace;
  vi.mocked(useSessionTrajectories).mockReturnValue({
    isSessionLoading: true,
    isTracesLoading: true,
    trajectories: [{ trace: { ...trace, agent_name: agentName }, spans: [] }],
  } as unknown as ReturnType<typeof useSessionTrajectories>);
};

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

const renderSession = () =>
  renderRoute(undefined, {
    history: `/workspaces/${WORKSPACE}/intake/sessions/${SESSION_ID}`,
    routes: [
      {
        path: '/workspaces/:workspace/intake/sessions/:sessionId',
        element: (
          <>
            <BreadcrumbLinks />
            <SessionDetailView workspace={WORKSPACE} sessionId={SESSION_ID} />
          </>
        ),
      },
    ],
  });

describe('SessionDetailView breadcrumb', () => {
  it("returns to the session's agent Traces tab", async () => {
    mockTraces('research-agent');
    renderSession();

    expect(await screen.findByRole('link', { name: 'Trace runs' })).toHaveAttribute(
      'href',
      `${getAgentDetailRoute(WORKSPACE, 'research-agent')}?tab=traces`
    );
  });

  it('falls back to the Agents list, labelled as such, when the traces carry no agent', async () => {
    mockTraces(undefined);
    renderSession();

    expect(await screen.findByRole('link', { name: 'Agents' })).toHaveAttribute(
      'href',
      getAgentsListRoute(WORKSPACE)
    );
    expect(screen.queryByRole('link', { name: 'Trace runs' })).not.toBeInTheDocument();
  });
});
