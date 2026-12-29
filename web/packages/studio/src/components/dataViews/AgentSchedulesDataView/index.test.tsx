// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { ENTITY_EMPTY_STATES } from '@nemo/common/src/components/EntityEmptyState/registry';
import {
  encodeColumnFiltersParam,
  FILTERS_SEARCH_PARAM,
} from '@nemo/common/src/hooks/useStudioDataViewState/columnFiltersParam';
import type { AgentSchedule } from '@nemo/sdk/generated/agents/schema/AgentSchedule';
import { AgentSchedulesDataView } from '@studio/components/dataViews/AgentSchedulesDataView';
import { PLATFORM_BASE_URL } from '@studio/constants/environment';
import { server } from '@studio/mocks/node';
import { TestProviders } from '@studio/tests/util/TestProviders';
import { render, screen, waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { http, HttpResponse } from 'msw';
import { MemoryRouter } from 'react-router';

const SCHEDULES_URL = `${PLATFORM_BASE_URL}/apis/agents/v2/workspaces/:workspace/schedules`;

const schedule = (overrides: Partial<AgentSchedule>): AgentSchedule => ({
  name: 'daily-report',
  workspace: 'default',
  agent: 'default/reporter',
  cron: '0 9 * * *',
  input: 'Summarize yesterday.',
  next_run_at: '2099-01-01T09:00:00Z',
  id: 'agent-schedule-1',
  entity_id: 'agent-schedule-1',
  parent: '',
  db_version: 1,
  created_at: '2026-12-01T00:00:00Z',
  created_by: null,
  updated_at: '2026-12-01T00:00:00Z',
  updated_by: null,
  ...overrides,
});

const mockSchedules = (schedules: AgentSchedule[]) => {
  const requests: URL[] = [];
  server.use(
    http.get(SCHEDULES_URL, ({ request }) => {
      requests.push(new URL(request.url));
      return HttpResponse.json({
        data: schedules,
        pagination: {
          page: 1,
          page_size: 25,
          current_page_size: schedules.length,
          total_pages: 1,
          total_results: schedules.length,
        },
      });
    })
  );
  return requests;
};

const sentFilter = (url?: URL) => JSON.parse(url?.searchParams.get('filter') ?? 'null');

const renderView = (agentName?: string, search = '') =>
  render(
    <MemoryRouter initialEntries={[`/${search}`]}>
      <TestProviders>
        <AgentSchedulesDataView
          workspace="default"
          agentName={agentName}
          getRunsSearch={(name) => `?schedule=${name}`}
        />
      </TestProviders>
    </MemoryRouter>
  );

describe('AgentSchedulesDataView', () => {
  it('links each schedule to its agent and latest job', async () => {
    mockSchedules([
      schedule({ last_job: 'daily-report-202612280900', last_run_at: '2026-12-28T09:00:04Z' }),
    ]);
    renderView();

    expect(await screen.findByText('daily-report')).toBeInTheDocument();
    expect(screen.getByText('0 9 * * *')).toBeInTheDocument();
    expect(screen.getByText('Summarize yesterday.')).toBeInTheDocument();
    expect(screen.getByRole('link', { name: 'reporter' })).toHaveAttribute(
      'href',
      '/workspaces/default/agents/reporter'
    );
    expect(
      screen.getByRole('link', { name: 'Last scheduled run: daily-report-202612280900' })
    ).toHaveAttribute('href', '/workspaces/default/jobs/daily-report-202612280900');
  });

  it('flags a run that could not be submitted and names the default input', async () => {
    mockSchedules([schedule({ input: null, last_error: "Agent 'default/reporter' not found." })]);
    renderView();

    expect(await screen.findByText('Not submitted')).toBeInTheDocument();
    expect(screen.getByText('Agent default')).toBeInTheDocument();
    expect(screen.queryByRole('link', { name: /last scheduled run/i })).not.toBeInTheDocument();
  });

  it('asks only for the given agent and drops the agent column', async () => {
    const requests = mockSchedules([schedule({})]);
    renderView('reporter');

    expect(await screen.findByText('daily-report')).toBeInTheDocument();
    expect(sentFilter(requests[0])).toEqual({ $and: [{ agent: { $eq: 'default/reporter' } }] });
    expect(screen.queryByRole('columnheader', { name: /agent/i })).not.toBeInTheDocument();
  });

  it.each([
    ['active', false],
    ['paused', true],
  ])('asks only for %s schedules and offers to clear the filter', async (status, paused) => {
    const user = userEvent.setup();
    const requests = mockSchedules([]);
    const filters = encodeColumnFiltersParam([{ id: 'status', value: status }]);
    renderView('reporter', `?${new URLSearchParams({ [FILTERS_SEARCH_PARAM]: filters })}`);

    const emptyState = within(await screen.findByTestId('entity-empty-state-no-results'));
    await user.click(emptyState.getByRole('button', { name: 'Clear Filters' }));

    expect(sentFilter(requests[0])).toEqual({
      $and: [{ agent: { $eq: 'default/reporter' } }, { paused: { $eq: paused } }],
    });
    expect(await screen.findByText(ENTITY_EMPTY_STATES.agentSchedules.heading)).toBeInTheDocument();
    expect(sentFilter(requests.at(-1))).toEqual({ $and: [{ agent: { $eq: 'default/reporter' } }] });
  });

  it('sends name search, agent and date filters to the API', async () => {
    const requests = mockSchedules([]);
    const range = { $gte: '2026-12-01T00:00:00.000Z', $lte: '2026-12-31T23:59:59.999Z' };
    const filters = encodeColumnFiltersParam([
      { id: 'agent', value: 'report' },
      { id: 'next_run_at', value: range },
      { id: 'last_run_at', value: range },
      { id: 'created_at', value: range },
    ]);
    renderView(undefined, `?${new URLSearchParams({ [FILTERS_SEARCH_PARAM]: filters })}`);

    await screen.findByTestId('entity-empty-state-no-results');
    const conditions = [
      { agent: { $like: 'report' } },
      { next_run_at: range },
      { paused: { $eq: false } },
      { last_run_at: range },
      { created_at: range },
    ];
    expect(sentFilter(requests[0])).toEqual({ $and: conditions });

    await userEvent.type(screen.getByPlaceholderText('Search schedules...'), 'daily');

    await waitFor(() =>
      expect(sentFilter(requests.at(-1))).toEqual({
        $and: [{ name: { $like: 'daily' } }, ...conditions],
      })
    );
  });

  it('sends no filter when none is set', async () => {
    const requests = mockSchedules([schedule({})]);
    renderView();

    expect(await screen.findByText('daily-report')).toBeInTheDocument();
    expect(requests[0].searchParams.has('filter')).toBe(false);
  });

  it('runs a schedule now and links to the new job', async () => {
    const user = userEvent.setup();
    mockSchedules([schedule({})]);
    server.use(
      http.post(`${SCHEDULES_URL}/:name/run`, ({ params }) =>
        HttpResponse.json({ job: `${params.name}-run-1a2b3c4d` }, { status: 201 })
      )
    );
    renderView();

    await user.click(await screen.findByRole('button', { name: /actions/i }));
    await user.click(await screen.findByText('Run now'));

    expect(await screen.findByText(/started a run of daily-report/i)).toBeInTheDocument();
    expect(screen.getByRole('link', { name: 'View job' })).toHaveAttribute(
      'href',
      '/workspaces/default/jobs/daily-report-run-1a2b3c4d'
    );
  });

  it('says why a schedule could not be run now', async () => {
    const user = userEvent.setup();
    mockSchedules([schedule({})]);
    server.use(
      http.post(`${SCHEDULES_URL}/:name/run`, () =>
        HttpResponse.json({ detail: "Agent 'default/reporter' not found." }, { status: 422 })
      )
    );
    renderView();

    await user.click(await screen.findByRole('button', { name: /actions/i }));
    await user.click(await screen.findByText('Run now'));

    expect(
      await screen.findByText(/could not run daily-report: .*'default\/reporter' not found/i)
    ).toBeInTheDocument();
  });

  it('pauses an active schedule and resumes it', async () => {
    const user = userEvent.setup();
    const current = schedule({});
    mockSchedules([current]);
    const setPaused = (paused: boolean) => () => {
      current.paused = paused;
      return HttpResponse.json(current);
    };
    server.use(
      http.post(`${SCHEDULES_URL}/:name/pause`, setPaused(true)),
      http.post(`${SCHEDULES_URL}/:name/resume`, setPaused(false))
    );
    renderView();
    expect(await screen.findByRole('cell', { name: 'Active' })).toBeInTheDocument();

    await user.click(screen.getByRole('button', { name: /actions/i }));
    await user.click(await screen.findByText('Pause'));

    expect(await screen.findByRole('cell', { name: 'Paused' })).toBeInTheDocument();
    expect(screen.getByText('Paused daily-report.')).toBeInTheDocument();

    await user.click(screen.getByRole('button', { name: /actions/i }));
    await user.click(await screen.findByText('Resume'));

    expect(await screen.findByRole('cell', { name: 'Active' })).toBeInTheDocument();
  });

  it('says why a schedule could not be paused', async () => {
    const user = userEvent.setup();
    mockSchedules([schedule({})]);
    server.use(
      http.post(`${SCHEDULES_URL}/:name/pause`, () =>
        HttpResponse.json({ detail: 'Try again.' }, { status: 409 })
      )
    );
    renderView();

    await user.click(await screen.findByRole('button', { name: /actions/i }));
    await user.click(await screen.findByText('Pause'));

    expect(
      await screen.findByText(/could not pause daily-report: .*try again/i)
    ).toBeInTheDocument();
    expect(screen.getByRole('cell', { name: 'Active' })).toBeInTheDocument();
  });

  it('explains how to create a first schedule', async () => {
    mockSchedules([]);
    renderView();

    expect(await screen.findByText(ENTITY_EMPTY_STATES.agentSchedules.heading)).toBeInTheDocument();
  });

  it('shows why the list failed to load', async () => {
    server.use(
      http.get(SCHEDULES_URL, () => HttpResponse.json({ detail: 'Not allowed' }, { status: 403 }))
    );
    renderView();

    expect(await screen.findByText(/not allowed/i)).toBeInTheDocument();
  });
});
