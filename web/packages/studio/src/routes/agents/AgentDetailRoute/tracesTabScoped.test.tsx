// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

vi.hoisted(() => {
  vi.stubEnv('VITE_FF_INTAKE_ENABLED', 'true');
});

import { encodeColumnFiltersParam } from '@nemo/common/src/hooks/useStudioDataViewState/columnFiltersParam';
import { getListSpansQueryKey } from '@nemo/sdk/generated/platform/spans';
import { getListTracesQueryKey } from '@nemo/sdk/generated/platform/traces';
import { ROUTES } from '@studio/constants/routes';
import { workspace1 } from '@studio/mocks/entity-store/projects';
import { mockSpansPage, mockTracesPage } from '@studio/mocks/intake/telemetry';
import { mockApiUrl } from '@studio/mocks/mockApiUrl';
import { server } from '@studio/mocks/node';
import { AgentDetailRoute } from '@studio/routes/agents/AgentDetailRoute';
import { getAgentDetailRoute } from '@studio/routes/utils';
import { LG_SELECTOR_TIMEOUT } from '@studio/tests/util/constants';
import { renderRoute, screen, waitFor } from '@studio/tests/util/render';
import userEvent from '@testing-library/user-event';
import { http, HttpResponse } from 'msw';

const AGENT = 'react-agent';
const OTHER_AGENT_TRACE = 'Trace from some other agent';

const renderDetail = (search = '') =>
  renderRoute(undefined, {
    history: `${getAgentDetailRoute(workspace1.workspace, AGENT)}${search}`,
    routes: [{ path: ROUTES.workspace.agentDetail, element: <AgentDetailRoute /> }],
  });

/** Serves the other agent's trace only when the request is not filtered to `AGENT`. */
const useScopedTraces = (requests: URL[] = [], matching = true) =>
  server.use(
    http.get(mockApiUrl(getListTracesQueryKey, ':workspace'), ({ request }) => {
      const url = new URL(request.url);
      requests.push(url);
      const scoped = url.searchParams.get('filter[agent_name]') === AGENT;
      const data = scoped
        ? matching
          ? [{ ...mockTracesPage.data[1], agent_name: AGENT }]
          : []
        : [
            { ...mockTracesPage.data[1], agent_name: AGENT },
            { ...mockTracesPage.data[0], name: OTHER_AGENT_TRACE, agent_name: 'other-agent' },
          ];
      return HttpResponse.json({
        ...mockTracesPage,
        data,
        pagination: { ...mockTracesPage.pagination, total_results: data.length },
      });
    })
  );

describe('AgentDetailRoute traces tab scoped to the agent', () => {
  it('requests only this agent’s traces and hides other agents’ traces', async () => {
    const requests: URL[] = [];
    useScopedTraces(requests);
    renderDetail('?tab=traces');

    await screen.findByText(
      'Answer customer policy question',
      {},
      { timeout: LG_SELECTOR_TIMEOUT }
    );
    expect(requests.length).toBeGreaterThan(0);
    for (const url of requests) {
      expect(url.searchParams.get('filter[agent_name]')).toBe(AGENT);
    }
    expect(screen.queryByText(OTHER_AGENT_TRACE)).not.toBeInTheDocument();
  });

  it('does not offer the agent column filter', async () => {
    const user = userEvent.setup();
    useScopedTraces();
    renderDetail('?tab=traces');

    await screen.findByText(
      'Answer customer policy question',
      {},
      { timeout: LG_SELECTOR_TIMEOUT }
    );
    await user.click(await screen.findByTestId('open-filters-button'));

    expect(await screen.findByTestId('column-filter-session_id')).toBeInTheDocument();
    expect(screen.queryByTestId('column-filter-agent_name')).not.toBeInTheDocument();
  });

  it('scopes span requests to the agent on ?view=spans', async () => {
    const filters: Array<string | null> = [];
    server.use(
      http.get(mockApiUrl(getListSpansQueryKey, ':workspace'), ({ request }) => {
        filters.push(new URL(request.url).searchParams.get('filter[agent_name]'));
        return HttpResponse.json(mockSpansPage);
      })
    );
    renderDetail('?tab=traces&view=spans');

    await waitFor(() => expect(filters.length).toBeGreaterThan(0), {
      timeout: LG_SELECTOR_TIMEOUT,
    });
    expect(filters.every((f) => f === AGENT)).toBe(true);
  });

  it('switches from traces to spans with the toggle and requests scoped spans', async () => {
    const user = userEvent.setup();
    const spanFilters: Array<string | null> = [];
    useScopedTraces();
    server.use(
      http.get(mockApiUrl(getListSpansQueryKey, ':workspace'), ({ request }) => {
        spanFilters.push(new URL(request.url).searchParams.get('filter[agent_name]'));
        return HttpResponse.json(mockSpansPage);
      })
    );
    renderDetail('?tab=traces');
    await screen.findByText(
      'Answer customer policy question',
      {},
      { timeout: LG_SELECTOR_TIMEOUT }
    );
    expect(spanFilters).toHaveLength(0);

    await user.click(screen.getByRole('radio', { name: 'Spans' }));

    await waitFor(() => expect(spanFilters).toContain(AGENT), { timeout: LG_SELECTOR_TIMEOUT });
    expect(spanFilters.every((f) => f === AGENT)).toBe(true);
  });

  it('keeps a started_at filter when switching from traces to spans', async () => {
    const user = userEvent.setup();
    const gte: Array<string | null> = [];
    useScopedTraces();
    server.use(
      http.get(mockApiUrl(getListSpansQueryKey, ':workspace'), ({ request }) => {
        gte.push(new URL(request.url).searchParams.get('filter[started_at][$gte]'));
        return HttpResponse.json(mockSpansPage);
      })
    );
    const filters = encodeColumnFiltersParam([
      { id: 'started_at', value: { $gte: '2026-01-02T00:00:00.000Z' } },
    ]);
    renderDetail(`?tab=traces&filters=${filters}`);
    await screen.findByText(
      'Answer customer policy question',
      {},
      { timeout: LG_SELECTOR_TIMEOUT }
    );

    await user.click(screen.getByRole('radio', { name: 'Spans' }));

    await waitFor(() => expect(gte.length).toBeGreaterThan(0), { timeout: LG_SELECTOR_TIMEOUT });
    expect(gte.every((v) => v === '2026-01-02T00:00:00.000Z')).toBe(true);
  });

  it.each([
    ['cleared every filter', ''],
    [
      'kept only a traces-only filter',
      encodeColumnFiltersParam([{ id: 'session_id', value: 'session-a' }]),
    ],
  ])(
    'keeps the default window off when switching from traces to spans after the user %s',
    async (_case, filters) => {
      const user = userEvent.setup();
      const gte: Array<string | null> = [];
      useScopedTraces();
      server.use(
        http.get(mockApiUrl(getListSpansQueryKey, ':workspace'), ({ request }) => {
          gte.push(new URL(request.url).searchParams.get('filter[started_at][$gte]'));
          return HttpResponse.json(mockSpansPage);
        })
      );
      renderDetail(`?tab=traces&filters=${filters}`);
      await screen.findByRole('radio', { name: 'Spans' }, { timeout: LG_SELECTOR_TIMEOUT });

      await user.click(screen.getByRole('radio', { name: 'Spans' }));

      await waitFor(() => expect(gte.length).toBeGreaterThan(0), {
        timeout: LG_SELECTOR_TIMEOUT,
      });
      expect(gte.every((v) => v === null)).toBe(true);
    }
  );

  it('opens the import modal pinned to the agent', async () => {
    const user = userEvent.setup();
    useScopedTraces();
    renderDetail('?tab=traces');

    await user.click(await screen.findByRole('button', { name: 'Import traces' }));
    await user.click(await screen.findByRole('tab', { name: 'Select files' }));

    expect(
      await screen.findByText(/Records that carry an agent are attributed to/)
    ).toHaveTextContent(AGENT);
  });
});
