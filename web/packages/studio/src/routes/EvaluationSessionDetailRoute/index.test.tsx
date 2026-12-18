// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { getGetSessionQueryKey } from '@nemo/sdk/generated/platform/sessions';
import { getListTracesQueryKey } from '@nemo/sdk/generated/platform/traces';
import { usePageCommands } from '@studio/components/CommandPalette/pageCommands';
import { mockTracesPage } from '@studio/mocks/intake/telemetry';
import { mockApiUrl } from '@studio/mocks/mockApiUrl';
import { server } from '@studio/mocks/node';
import { EvaluationSessionDetailRoute } from '@studio/routes/EvaluationSessionDetailRoute';
import { renderRoute, screen, waitFor } from '@studio/tests/util/render';
import { act } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { http, HttpResponse } from 'msw';

vi.mock('@studio/components/CommandPalette/pageCommands', () => ({ usePageCommands: vi.fn() }));

/** The latest actions this route registered, skipping any registered by nested views. */
const routeActions = () =>
  vi
    .mocked(usePageCommands)
    .mock.calls.map(([actions]) => actions)
    .reverse()
    .find((actions) => actions.some((action) => action.id === 'session.clear-compare')) ?? [];

const renderSessionDetail = (search = '') =>
  renderRoute(undefined, {
    history: `/workspaces/default/experiment/my-group/my-experiment/sessions/session-agent-run-001${search}`,
    routes: [
      {
        path: '/workspaces/:workspace/experiment/:experimentName/:evaluationName/sessions/:sessionId',
        element: <EvaluationSessionDetailRoute />,
      },
    ],
  });

describe('EvaluationSessionDetailRoute', () => {
  it('does not offer deletion when the evaluation session is missing', async () => {
    server.use(
      http.get(
        mockApiUrl(getGetSessionQueryKey, ':workspace', ':sessionId'),
        () => new HttpResponse(null, { status: 404 })
      )
    );
    renderSessionDetail();
    expect(await screen.findByText('Session Not Found')).toBeVisible();
    expect(
      screen.queryByRole('button', { name: 'Delete session telemetry' })
    ).not.toBeInTheDocument();
  });

  it('renders an evaluation session summary', async () => {
    const traceModes: Array<string | null> = [];
    server.use(
      http.get(mockApiUrl(getListTracesQueryKey, ':workspace'), ({ request }) => {
        const url = new URL(request.url);
        traceModes.push(url.searchParams.get('mode'));
        const sessionId = url.searchParams.get('filter[session_id]');
        const data = mockTracesPage.data
          .filter((trace) => trace.session_id === sessionId)
          .map((trace) => ({ ...trace, experiment_context: undefined }));
        return HttpResponse.json({
          ...mockTracesPage,
          data,
          pagination: {
            ...mockTracesPage.pagination,
            current_page_size: data.length,
            total_results: data.length,
          },
        });
      })
    );

    renderSessionDetail();

    expect(await screen.findByText('Test case: case-0042')).toBeInTheDocument();
    expect(screen.queryByText('2 traces')).not.toBeInTheDocument();
    expect(
      screen.queryByRole('button', { name: 'Delete session telemetry' })
    ).not.toBeInTheDocument();
    await waitFor(() => expect(traceModes).toEqual(['summary']));
  });

  it('retains evaluation context while rendering a selected trace', async () => {
    const user = userEvent.setup();
    renderSessionDetail('?traceId=trace-agent-run-001');

    expect(await screen.findByText('Test case: case-0042')).toBeInTheDocument();
    await user.click(screen.getByRole('tab', { name: 'Trace' }));
    expect(await screen.findByText('Evaluation Context')).toBeInTheDocument();
    expect(screen.queryByRole('link', { name: 'Intake' })).not.toBeInTheDocument();
    expect(
      screen.queryByRole('button', { name: 'Delete session telemetry' })
    ).not.toBeInTheDocument();
  });

  it('offers the "Compare against evaluation run" entry point on the single session view', async () => {
    renderSessionDetail();

    // The selector enables once the test case's sibling runs resolve.
    const trigger = await screen.findByRole('combobox', {
      name: 'Compare against evaluation run',
    });
    await waitFor(() => expect(trigger).not.toHaveAttribute('data-disabled'));
  });

  it('offers clearing the comparison in the command palette only while comparing', async () => {
    renderSessionDetail('?compareWith=session-agent-run-002');
    await screen.findByRole('button', { name: 'Clear' });
    expect(
      routeActions()
        .filter((action) => action.enabled !== false)
        .map((action) => action.id)
    ).toEqual(['session.clear-compare']);

    act(() =>
      routeActions()
        .find((action) => action.id === 'session.clear-compare')!
        .perform()
    );
    expect(
      await screen.findByRole('combobox', { name: 'Compare against evaluation run' })
    ).toBeInTheDocument();
    expect(screen.queryByRole('button', { name: 'Clear' })).not.toBeInTheDocument();
    expect(routeActions().filter((action) => action.enabled !== false)).toEqual([]);
  });
});
