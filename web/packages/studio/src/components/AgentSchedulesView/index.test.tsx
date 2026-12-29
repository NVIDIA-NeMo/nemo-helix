// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { ENTITY_EMPTY_STATES } from '@nemo/common/src/components/EntityEmptyState/registry';
import { AgentSchedulesView } from '@studio/components/AgentSchedulesView';
import { PLATFORM_BASE_URL } from '@studio/constants/environment';
import { server } from '@studio/mocks/node';
import { TestProviders } from '@studio/tests/util/TestProviders';
import { render, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { http, HttpResponse } from 'msw';
import { MemoryRouter } from 'react-router';

const AGENTS_URL = `${PLATFORM_BASE_URL}/apis/agents/v2/workspaces/:workspace`;
const ANY_TRIGGER = { 'spec.request.schedule.trigger': { $in: ['scheduled', 'manual'] } };

const page = (data: object[]) => ({
  data,
  pagination: {
    page: 1,
    page_size: 50,
    current_page_size: data.length,
    total_pages: 1,
    total_results: data.length,
  },
});

const run = (name: string, trigger: 'scheduled' | 'manual', status: string) => ({
  name,
  workspace: 'default',
  created_at: '2026-12-28T09:00:04Z',
  status,
  spec: {
    agent_ref: 'default/reporter',
    request: { agent: 'default/reporter', schedule: { name: 'daily-report', trigger } },
  },
});

const mockRuns = (runs: object[]) => {
  const filters: unknown[] = [];
  server.use(
    http.get(`${AGENTS_URL}/schedules`, () =>
      HttpResponse.json(
        page([
          {
            name: 'daily-report',
            workspace: 'default',
            agent: 'default/reporter',
            cron: '0 9 * * *',
            next_run_at: '2099-01-01T09:00:00Z',
            created_at: '2026-12-01T00:00:00Z',
          },
        ])
      )
    ),
    http.get(`${AGENTS_URL}/jobs/execute`, ({ request }) => {
      filters.push(JSON.parse(new URL(request.url).searchParams.get('filter') ?? '{}'));
      return HttpResponse.json(page(runs));
    })
  );
  return filters;
};

const renderView = (search = '', agentName?: string) =>
  render(
    <MemoryRouter initialEntries={[`/workspaces/default/agent-schedules${search}`]}>
      <TestProviders>
        <AgentSchedulesView workspace="default" agentName={agentName} />
      </TestProviders>
    </MemoryRouter>
  );

describe('AgentSchedulesView', () => {
  it('lists the runs of every schedule with how each was started', async () => {
    const user = userEvent.setup();
    const filters = mockRuns([
      run('daily-report-202612280900', 'scheduled', 'completed'),
      run('daily-report-run-1a2b3c4d', 'manual', 'error'),
    ]);
    renderView();
    await screen.findByText('0 9 * * *');

    await user.click(screen.getByRole('radio', { name: 'Runs' }));

    const scheduled = await screen.findByRole('row', { name: /daily-report-202612280900/ });
    expect(scheduled).toHaveTextContent('Scheduled');
    expect(scheduled).toHaveTextContent(/completed/i);
    const manual = screen.getByRole('row', { name: /daily-report-run-1a2b3c4d/ });
    expect(manual).toHaveTextContent('Run now');
    expect(manual).toHaveTextContent(/error/i);
    expect(screen.getAllByRole('link', { name: 'reporter' })[0]).toHaveAttribute(
      'href',
      '/workspaces/default/agents/reporter'
    );
    expect(filters).toEqual([ANY_TRIGGER]);
  });

  it("opens one schedule's runs from its row", async () => {
    const user = userEvent.setup();
    const filters = mockRuns([run('daily-report-202612280900', 'scheduled', 'completed')]);
    renderView();

    await user.click(await screen.findByRole('button', { name: /actions/i }));
    await user.click(await screen.findByText('View runs'));

    expect(await screen.findByText('daily-report-202612280900')).toBeInTheDocument();
    await waitFor(() =>
      expect(filters.at(-1)).toEqual({
        ...ANY_TRIGGER,
        'spec.request.schedule.name': { $eq: 'daily-report' },
      })
    );
  });

  it("asks only for the given agent's runs and drops the agent column", async () => {
    const filters = mockRuns([run('daily-report-202612280900', 'scheduled', 'completed')]);
    renderView('?tab=schedules&view=runs', 'reporter');

    expect(await screen.findByText('daily-report-202612280900')).toBeInTheDocument();
    expect(filters[0]).toEqual({ ...ANY_TRIGGER, 'spec.agent_ref': { $eq: 'default/reporter' } });
    expect(screen.queryByRole('columnheader', { name: /agent/i })).not.toBeInTheDocument();
  });

  it('explains an empty history and why one failed to load', async () => {
    mockRuns([]);
    const { unmount } = renderView('?view=runs');
    expect(
      await screen.findByText(ENTITY_EMPTY_STATES.agentScheduleRuns.heading)
    ).toBeInTheDocument();
    unmount();

    server.use(
      http.get(`${AGENTS_URL}/jobs/execute`, () =>
        HttpResponse.json({ detail: 'Not allowed' }, { status: 403 })
      )
    );
    renderView('?view=runs');
    expect(await screen.findByText(/not allowed/i)).toBeInTheDocument();
  });
});
