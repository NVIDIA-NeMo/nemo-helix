// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import {
  FILTERS_SEARCH_PARAM,
  encodeColumnFiltersParam,
} from '@nemo/common/src/hooks/useStudioDataViewState/columnFiltersParam';
import type { AgentDeployment } from '@nemo/sdk/generated/agents/schema/AgentDeployment';
import { SessionStatus } from '@nemo/sdk/generated/agents/schema/SessionStatus';
import { AGENT_SESSIONS_URL, agentSessionFixture } from '@studio/mocks/handlers/agentSessions';
import { server } from '@studio/mocks/node';
import { AgentSessionsTable } from '@studio/routes/agents/AgentDetailRoute/sessions/AgentSessionsTable';
import { LOCATION_DISPLAY_TEST_ID } from '@studio/tests/util/constants';
import { LocationDisplay } from '@studio/tests/util/LocationDisplay';
import { renderRoute, screen } from '@studio/tests/util/render';
import userEvent from '@testing-library/user-event';
import { http, HttpResponse } from 'msw';

const deployment = { id: 'dep-1', name: 'calc-dep' } as AgentDeployment;

const mockList = (sessions = [agentSessionFixture('a', 'dep-1')]) => {
  const filters: (string | null)[] = [];
  server.use(
    http.get(AGENT_SESSIONS_URL, ({ request }) => {
      filters.push(new URL(request.url).search);
      return HttpResponse.json({ data: sessions, pagination: { total_results: sessions.length } });
    })
  );
  return filters;
};

describe('AgentSessionsTable', () => {
  it('lists the selected deployment’s sessions and links each to its viewer', async () => {
    const filters = mockList([
      {
        ...agentSessionFixture('a', 'dep-1'),
        status: SessionStatus.lost,
        first_active_at: '2026-01-01T00:00:00Z',
      },
    ]);
    renderRoute(
      <>
        <AgentSessionsTable workspace="default" agentName="calc" deployment={deployment} />
        <LocationDisplay />
      </>
    );

    const cell = await screen.findByText('session-a');
    expect(screen.getByText('Lost', { selector: '[data-testid="nv-badge"]' })).toBeInTheDocument();
    expect(decodeURIComponent(filters[0] ?? '')).toContain('dep-1');
    await userEvent.click(cell);
    expect(screen.getByTestId(LOCATION_DISPLAY_TEST_ID)).toHaveTextContent(
      '/workspaces/default/agents/calc/sessions/uuid-a'
    );
  });

  it('marks an active session with no messages and does not open it', async () => {
    mockList();
    renderRoute(
      <>
        <AgentSessionsTable workspace="default" agentName="calc" deployment={deployment} />
        <LocationDisplay />
      </>
    );

    expect(
      await screen.findByText('No messages', { selector: '[data-testid="nv-badge"]' })
    ).toBeInTheDocument();
    await userEvent.click(screen.getByText('session-a'));
    expect(screen.getByTestId(LOCATION_DISPLAY_TEST_ID)).not.toHaveTextContent('/sessions/');
  });

  it('sends the status filter to the server', async () => {
    const filters = mockList();
    const status = encodeColumnFiltersParam([{ id: 'status', value: 'expired' }]);
    renderRoute(
      <AgentSessionsTable workspace="default" agentName="calc" deployment={deployment} />,
      {
        history: `/?${FILTERS_SEARCH_PARAM}=${status}`,
      }
    );

    await screen.findByText('session-a');
    expect(decodeURIComponent(filters.at(-1) ?? '')).toContain('expired');
  });

  it('dims a session with no messages and explains why on hover', async () => {
    mockList();
    renderRoute(
      <AgentSessionsTable workspace="default" agentName="calc" deployment={deployment} />
    );

    await userEvent.hover(await screen.findByText('session-a'));
    const [tooltip] = await screen.findAllByRole('tooltip');
    expect(tooltip).toHaveTextContent('No messages available.');
  });

  it('shows the empty state without requesting sessions when no deployment is selected', async () => {
    const filters = mockList();
    renderRoute(<AgentSessionsTable workspace="default" agentName="calc" />);

    expect(await screen.findByText('No sessions yet')).toBeInTheDocument();
    expect(filters).toHaveLength(0);
  });
});
