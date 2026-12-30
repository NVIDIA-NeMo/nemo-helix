// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

vi.hoisted(() => {
  vi.stubEnv('VITE_FF_OPTIMIZER_ENABLED', 'true');
});

import { JOB_POLLING_INTERVAL_MS } from '@nemo/common/src/constants';
import type { ExecuteJob } from '@nemo/sdk/generated/agents/schema';
import { getCompassGetAnalysisConfigQueryKey } from '@nemo/sdk/generated/compass/compass-analysis-configs';
import { getCompassListInsightsQueryKey } from '@nemo/sdk/generated/compass/compass-insights';
import type { InsightListItem } from '@nemo/sdk/generated/compass/schema';
import { LIST_POLL_MS } from '@studio/api/useLatestAnalysisRun';
import { ROUTES } from '@studio/constants/routes';
import { workspace1 } from '@studio/mocks/entity-store/projects';
import {
  analysisJobCreateHandler,
  analysisJobHandlers,
  mockAnalysisJob,
  mockInsights,
} from '@studio/mocks/handlers/insights';
import { mockApiUrl } from '@studio/mocks/mockApiUrl';
import { server } from '@studio/mocks/node';
import { AgentDetailRoute } from '@studio/routes/agents/AgentDetailRoute';
import { getAgentDetailRoute } from '@studio/routes/utils';
import { act, renderRoute, screen, waitFor, within } from '@studio/tests/util/render';
import userEvent from '@testing-library/user-event';
import { http, HttpResponse } from 'msw';

const renderDetail = (search = '') =>
  renderRoute(undefined, {
    history: `${getAgentDetailRoute(workspace1.workspace, 'react-agent')}${search}`,
    routes: [{ path: ROUTES.workspace.agentDetail, element: <AgentDetailRoute /> }],
  });

const checkActiveTab = async (tab: string) => {
  expect(await screen.findByRole('tab', { name: tab })).toHaveAttribute('aria-selected', 'true');
};

let latest: ExecuteJob | undefined;
let findings: InsightListItem[];

const runButton = () => screen.findByRole('button', { name: 'Get Insights' });
// The header's deployment picker carries its own status badge, so run statuses are read off the tab.
const tabPanel = () => within(screen.getByRole('tabpanel'));
const nextPoll = (ms = JOB_POLLING_INTERVAL_MS) => act(() => vi.advanceTimersByTimeAsync(ms));
const tile = (label: string) =>
  screen
    .getAllByTestId('stat-tile-surface')
    .find((surface) => within(surface).queryByText(label, { exact: true }));

beforeEach(() => {
  latest = undefined;
  findings = mockInsights;
  server.use(
    ...analysisJobHandlers(() => (latest ? [latest] : [])),
    http.get(mockApiUrl(getCompassListInsightsQueryKey, ':workspace'), ({ request }) => {
      const status = new URL(request.url).searchParams.get('status');
      const data = status ? findings.filter((finding) => finding.status === status) : findings;
      return HttpResponse.json({
        data,
        pagination: {
          page: 1,
          page_size: 100,
          current_page_size: data.length,
          total_pages: 1,
          total_results: data.length,
        },
      });
    })
  );
});

afterEach(() => {
  vi.useRealTimers();
});

describe('AgentDetailRoute insights tab', () => {
  it('summarizes the insights and periodic analysis when the tab is selected', async () => {
    const user = userEvent.setup();
    findings = [
      { ...mockInsights[0], id: 'open-1', status: 'open' },
      { ...mockInsights[0], id: 'resolved-1', status: 'resolved' },
    ];
    renderDetail();

    await user.click(await screen.findByRole('tab', { name: 'Insights' }));
    await checkActiveTab('Insights');

    await waitFor(() => expect(tile('Open insights')).toHaveTextContent('1'));
    expect(tile('Insights')).toHaveTextContent('2');
    expect(tile('Periodic analysis')).toHaveTextContent('On');
    expect(screen.getByRole('button', { name: 'Insights settings' })).toBeInTheDocument();
  });

  it('shows periodic analysis as not set up for an agent with no config', async () => {
    server.use(
      http.get(mockApiUrl(getCompassGetAnalysisConfigQueryKey, ':workspace', ':agent'), () =>
        HttpResponse.json({ detail: 'Not found' }, { status: 404 })
      )
    );
    renderDetail('?tab=insights');

    await waitFor(() => expect(tile('Periodic analysis')).toHaveTextContent('Not set up'));
    expect(await runButton()).toBeEnabled();
  });

  it('says when the analysis settings fail to load', async () => {
    server.use(
      http.get(mockApiUrl(getCompassGetAnalysisConfigQueryKey, ':workspace', ':agent'), () =>
        HttpResponse.json({ detail: 'Server error' }, { status: 500 })
      )
    );
    renderDetail('?tab=insights');

    await waitFor(() =>
      expect(tile('Periodic analysis')).toHaveTextContent("Couldn't load settings")
    );
    expect(await runButton()).toBeDisabled();
    expect(screen.getByRole('button', { name: 'Insights settings' })).toBeDisabled();
  });

  it('opens on the insights tab from a ?tab=insights link', async () => {
    renderDetail('?tab=insights');
    await checkActiveTab('Insights');
  });

  it("switches to the agent's analysis runs, starting from their first page", async () => {
    const user = userEvent.setup();
    latest = mockAnalysisJob('react-agent', 'completed', {
      context: { agent: 'react-agent', fast_model: 'default/fast-model', since: '' },
    });
    renderDetail('?tab=insights&page=2');

    await user.click(await screen.findByRole('radio', { name: 'Jobs' }));

    expect(await tabPanel().findByText('analysis-run-1')).toBeInTheDocument();
    expect(tabPanel().getByText('All history')).toBeInTheDocument();
    expect(tabPanel().getByText('default/fast-model')).toBeInTheDocument();
    expect(tabPanel().getByText('Completed')).toBeInTheDocument();
  });
});

describe('AgentDetailRoute insights tab analysis runs', () => {
  it('shows the queued run in the jobs view and disables Get Insights once a run is started', async () => {
    const user = userEvent.setup();
    server.use(
      analysisJobCreateHandler((_body, job) => {
        latest = job;
      })
    );
    renderDetail('?tab=insights');

    await user.click(await runButton());
    await user.click(
      within(await screen.findByRole('dialog')).getByRole('button', { name: 'Get Insights' })
    );

    expect(await tabPanel().findByText('Queued')).toBeInTheDocument();
    expect(screen.getByRole('radio', { name: 'Jobs' })).toBeChecked();
    expect(screen.queryByRole('dialog')).not.toBeInTheDocument();
    expect(await screen.findByText('Queued analysis run "analysis-run-1".')).toBeInTheDocument();
    await waitFor(async () => expect(await runButton()).toBeDisabled());
  });

  it('follows a run from queued to running to completed and reports new findings', async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    latest = mockAnalysisJob('react-agent', 'created');
    renderDetail('?tab=insights&view=jobs');

    expect(await tabPanel().findByText('Queued')).toBeInTheDocument();
    expect(await runButton()).toBeDisabled();

    latest = mockAnalysisJob('react-agent', 'active');
    await nextPoll();
    expect(await tabPanel().findByText('Running')).toBeInTheDocument();
    expect(await runButton()).toBeDisabled();

    findings = [
      {
        ...mockInsights[0],
        id: 'ins-new',
        name: 'new-finding',
        created_at: '2026-08-14T09:30:00Z',
      },
      ...mockInsights,
    ];
    latest = mockAnalysisJob('react-agent', 'completed');
    await nextPoll();

    expect(await screen.findByText('Analysis complete: 1 new finding.')).toBeInTheDocument();
    expect(tabPanel().getByText('Completed')).toBeInTheDocument();
    expect(await runButton()).toBeEnabled();
  });

  it('reports a failed run and re-enables Get Insights', async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    latest = mockAnalysisJob('react-agent', 'active');
    renderDetail('?tab=insights&view=jobs');

    expect(await tabPanel().findByText('Running')).toBeInTheDocument();

    latest = mockAnalysisJob('react-agent', 'error');
    await nextPoll();

    expect(
      await screen.findByText(
        'Analysis run "analysis-run-1" failed. Open the run\'s job to read its logs.'
      )
    ).toBeInTheDocument();
    expect(tabPanel().getByText('Failed')).toBeInTheDocument();
    expect(await runButton()).toBeEnabled();
  });

  it('picks up a run started outside the page on the next list poll', async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    renderDetail('?tab=insights&view=jobs');

    expect(await tabPanel().findByText('No analysis runs yet')).toBeInTheDocument();
    await waitFor(async () => expect(await runButton()).toBeEnabled());

    latest = mockAnalysisJob('react-agent', 'active');
    await nextPoll(LIST_POLL_MS);

    expect(await tabPanel().findByText('Running')).toBeInTheDocument();
    expect(await runButton()).toBeDisabled();
  });

  it('does not block new runs on a paused job', async () => {
    latest = mockAnalysisJob('react-agent', 'paused');
    renderDetail('?tab=insights&view=jobs');

    expect(await tabPanel().findByText('analysis-run-1')).toBeInTheDocument();
    await waitFor(async () => expect(await runButton()).toBeEnabled());
  });

  it('does not toast for a run that had already finished when the page opened', async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    latest = mockAnalysisJob('react-agent', 'completed');
    renderDetail('?tab=insights&view=jobs');

    expect(await tabPanel().findByText('Completed')).toBeInTheDocument();
    await nextPoll();
    expect(screen.queryByText(/Analysis complete/)).not.toBeInTheDocument();
  });
});
