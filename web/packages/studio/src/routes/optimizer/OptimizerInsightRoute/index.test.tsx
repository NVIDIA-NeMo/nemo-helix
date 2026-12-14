// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { ENTITY_EMPTY_STATES } from '@nemo/common/src/components/EntityEmptyState/registry';
import { getCompassGetInsightQueryKey } from '@nemo/sdk/generated/compass/compass-insights';
import type { Insight } from '@nemo/sdk/generated/compass/schema';
import {
  getGetEvaluationQueryKey,
  getListEvaluationsQueryKey,
} from '@nemo/sdk/generated/platform/evaluations';
import { getListExperimentsQueryKey } from '@nemo/sdk/generated/platform/experiments';
import type { ExperimentResponse } from '@nemo/sdk/generated/platform/schema';
import { usePageCommands } from '@studio/components/CommandPalette/pageCommands';
import { ROUTES } from '@studio/constants/routes';
import { mockApiUrl } from '@studio/mocks/mockApiUrl';
import { server } from '@studio/mocks/node';
import { OptimizerInsightRoute } from '@studio/routes/optimizer/OptimizerInsightRoute';
import { getEvaluationDetailRoute, getOptimizerInsightRoute } from '@studio/routes/utils';
import { act, renderRoute, screen, waitFor, within } from '@studio/tests/util/render';
import { QueryClient, type QueryClientConfig } from '@tanstack/react-query';
import userEvent from '@testing-library/user-event';
import { http, HttpResponse } from 'msw';
import { useParams } from 'react-router';

vi.mock('@studio/components/CommandPalette/pageCommands', () => ({ usePageCommands: vi.fn() }));

const pageActions = () => vi.mocked(usePageCommands).mock.lastCall?.[0] ?? [];
const enabledIds = () =>
  pageActions()
    .filter((a) => a.enabled !== false)
    .map((a) => a.id);

const WORKSPACE = 'workspace-a';
const INSIGHT_ID = 'insight-a';
const INSIGHT_URL = mockApiUrl(getCompassGetInsightQueryKey, ':workspace', ':insightId');
const GROUPS_URL = mockApiUrl(getListExperimentsQueryKey, ':workspace');
const EVALUATIONS_URL = mockApiUrl(getListEvaluationsQueryKey, ':workspace');

const insight: Insight = {
  id: INSIGHT_ID,
  entity_id: INSIGHT_ID,
  parent: `ws-${WORKSPACE}`,
  db_version: 1,
  name: INSIGHT_ID,
  workspace: WORKSPACE,
  title: 'Slow responses',
  description: 'The agent responds too slowly.',
  agent: 'research-agent',
  status: 'open',
  evidence: [],
  created_at: '2026-07-19T12:00:00Z',
  created_by: 'user@example.com',
  updated_at: '2026-07-19T12:00:00Z',
  updated_by: 'user@example.com',
};

const pagination = ({
  page = 1,
  pageSize = 10,
  currentPageSize = 0,
  totalResults = 0,
}: {
  page?: number;
  pageSize?: number;
  currentPageSize?: number;
  totalResults?: number;
} = {}) => ({
  page,
  page_size: pageSize,
  current_page_size: currentPageSize,
  total_pages: Math.ceil(totalResults / pageSize),
  total_results: totalResults,
});

const makeGroup = (id: string, overrides: Partial<ExperimentResponse> = {}): ExperimentResponse =>
  ({
    id,
    name: `${id}-name`,
    workspace: WORKSPACE,
    insight_id: insight.id,
    default_sort: '-created_at',
    summary: `${id} summary`,
    description: `${id} description`,
    evaluation_count: 3,
    created_at: '2026-07-19T12:00:00Z',
    updated_at: '2026-07-20T12:00:00Z',
    ...overrides,
  }) as ExperimentResponse;

const ExperimentDestination = () => {
  const { experimentName } = useParams();
  return <div>{`Opened ${experimentName}`}</div>;
};

const renderInsight = (
  history = getOptimizerInsightRoute(WORKSPACE, INSIGHT_ID),
  queryClientConfig?: QueryClientConfig
) =>
  renderRoute(undefined, {
    history,
    testProviderOptions: { queryClientConfig },
    routes: [
      { path: ROUTES.workspace.optimizerInsight, element: <OptimizerInsightRoute /> },
      {
        path: ROUTES.workspace.experimentDetail,
        element: <ExperimentDestination />,
      },
    ],
  });

describe('OptimizerInsightRoute experiments', () => {
  beforeEach(() => {
    server.use(
      http.get(INSIGHT_URL, () => HttpResponse.json(insight)),
      http.get(GROUPS_URL, () => HttpResponse.json({ data: [], pagination: pagination() }))
    );
  });

  it('renders a compact Experiments list without requesting Evaluations', async () => {
    const group = makeGroup('latency-experiment');
    const evaluationRequest = vi.fn(() => HttpResponse.json({}));
    server.use(
      http.get(GROUPS_URL, ({ request }) => {
        const params = new URL(request.url).searchParams;
        expect(params.get('filter[insight_id]')).toBe(INSIGHT_ID);
        return HttpResponse.json({
          data: [group],
          pagination: pagination({ currentPageSize: 1, totalResults: 1 }),
        });
      }),
      http.get(EVALUATIONS_URL, evaluationRequest)
    );

    renderInsight();

    const row = await screen.findByRole('row', { name: new RegExp(group.name) });
    expect(within(row).getByText(String(group.evaluation_count))).toBeInTheDocument();
    expect(evaluationRequest).not.toHaveBeenCalled();
  });

  it('distinguishes a group-list failure from a successful empty page', async () => {
    server.use(http.get(GROUPS_URL, () => new HttpResponse(null, { status: 500 })));
    const { unmount } = renderInsight();

    expect(await screen.findByText('Failed to load experiments')).toBeInTheDocument();
    expect(
      screen.queryByText(ENTITY_EMPTY_STATES.insightExperiments.subheading)
    ).not.toBeInTheDocument();
    unmount();

    server.use(
      http.get(GROUPS_URL, () => HttpResponse.json({ data: [], pagination: pagination() }))
    );
    renderInsight();

    expect(
      await screen.findByText(ENTITY_EMPTY_STATES.insightExperiments.subheading)
    ).toBeInTheDocument();
    expect(screen.queryByText('Failed to load experiments')).not.toBeInTheDocument();
  });

  it('requests and displays only the selected Experiment page', async () => {
    const user = userEvent.setup();
    const firstPageGroups = Array.from({ length: 10 }, (_unused, index) =>
      makeGroup(`page-one-${index + 1}`)
    );
    const secondPageGroup = makeGroup('page-two-1');
    const requests: Array<{ page: string | null; pageSize: string | null }> = [];

    server.use(
      http.get(GROUPS_URL, ({ request }) => {
        const params = new URL(request.url).searchParams;
        const page = params.get('page');
        requests.push({ page, pageSize: params.get('page_size') });
        return HttpResponse.json({
          data: page === '2' ? [secondPageGroup] : firstPageGroups,
          pagination: pagination({
            page: Number(page ?? 1),
            currentPageSize: page === '2' ? 1 : 10,
            totalResults: 11,
          }),
        });
      })
    );

    renderInsight();

    expect(await screen.findByText(firstPageGroups[0].name)).toBeInTheDocument();
    expect(screen.queryByText(secondPageGroup.name)).not.toBeInTheDocument();

    const nextPageButton = screen
      .getAllByRole('button', { name: /next page/i })
      .find((button) => !button.hasAttribute('disabled'));
    if (!nextPageButton) {
      throw new Error('Enabled Experiments next-page button not found');
    }
    await user.click(nextPageButton);

    expect(await screen.findByText(secondPageGroup.name)).toBeInTheDocument();
    expect(screen.queryByText(firstPageGroups[0].name)).not.toBeInTheDocument();
    await waitFor(() =>
      expect(requests).toEqual([
        { page: '1', pageSize: '10' },
        { page: '2', pageSize: '10' },
      ])
    );

    await user.click(screen.getByText(secondPageGroup.name));
    expect(await screen.findByText(`Opened ${secondPageGroup.name}`)).toBeInTheDocument();
  });

  it.each([false, true])('resolves with optional explicit evidence: %s', async (attach) => {
    const update = vi.fn();
    server.use(
      http.patch(INSIGHT_URL, async ({ request }) => {
        const data = (await request.json()) as Partial<Insight>;
        update(data);
        return HttpResponse.json({
          ...insight,
          ...data,
          resolved_by_evaluation_id: data.resolved_by_evaluation ? 'recorded-id' : null,
        });
      })
    );
    renderInsight();
    const user = userEvent.setup();
    await user.click(await screen.findByRole('button', { name: 'Resolve' }));
    const dialog = within(screen.getByRole('dialog'));
    if (attach) {
      await user.type(dialog.getByRole('textbox', { name: /intake evaluation name/i }), 'round-3');
      await user.type(dialog.getByRole('textbox', { name: /resolution note/i }), 'Passed val');
    }
    await user.click(dialog.getByRole('button', { name: 'Resolve' }));
    await waitFor(() =>
      expect(update).toHaveBeenCalledWith(
        attach
          ? {
              status: 'resolved',
              resolved_by_evaluation: 'round-3',
              resolution_note: 'Passed val',
            }
          : { status: 'resolved' }
      )
    );
    await waitFor(() => expect(screen.queryByRole('dialog')).not.toBeInTheDocument());
  });

  it('keeps the resolution input visible if an older Compass server drops it', async () => {
    server.use(
      http.patch(INSIGHT_URL, () => HttpResponse.json({ ...insight, status: 'resolved' }))
    );
    renderInsight();
    const user = userEvent.setup();
    await user.click(await screen.findByRole('button', { name: 'Resolve' }));
    const dialog = within(screen.getByRole('dialog'));
    const note = dialog.getByRole('textbox', { name: /resolution note/i });
    await user.type(note, 'Passed val');
    await user.click(dialog.getByRole('button', { name: 'Resolve' }));
    expect(
      await screen.findByText(/server did not save the resolution evidence/i)
    ).toBeInTheDocument();
    expect(note).toHaveValue('Passed val');
  });

  it('edits a resolved note without reopening or rebinding its evaluation', async () => {
    const resolved = {
      ...insight,
      status: 'resolved',
      resolved_by_evaluation: 'candidate',
      resolved_by_evaluation_id: 'recorded-id',
      resolution_note: 'Old note',
    };
    const update = vi.fn();
    server.use(
      http.get(INSIGHT_URL, () => HttpResponse.json(resolved)),
      http.get(
        mockApiUrl(getGetEvaluationQueryKey, WORKSPACE, 'candidate'),
        () => new HttpResponse(null, { status: 404 })
      ),
      http.patch(INSIGHT_URL, async ({ request }) => {
        const data = (await request.json()) as Partial<Insight>;
        update(data);
        return HttpResponse.json({ ...resolved, ...data });
      })
    );
    renderInsight();
    const user = userEvent.setup();
    await user.click(await screen.findByRole('button', { name: 'Edit resolution' }));
    const dialog = within(screen.getByRole('dialog'));
    const evaluation = dialog.getByRole('textbox', { name: /intake evaluation name/i });
    const note = dialog.getByRole('textbox', { name: /resolution note/i });
    expect(evaluation).toHaveValue('candidate');
    expect(note).toHaveValue('Old note');
    await user.clear(note);
    await user.click(dialog.getByRole('button', { name: 'Save' }));
    await waitFor(() => expect(update).toHaveBeenCalledWith({ resolution_note: null }));
    await waitFor(() => expect(screen.queryByRole('dialog')).not.toBeInTheDocument());
  });

  it.each(['original', 'recreated', 'no visible group', 'denied'])(
    'uses only the recorded evaluation identity and a real membership: %s',
    async (scenario) => {
      const group = makeGroup('membership-id', { name: 'experiment-route-name' });
      const name = 'candidate';
      const membershipRequests = vi.fn();
      server.use(
        http.get(INSIGHT_URL, () =>
          HttpResponse.json({
            ...insight,
            status: 'resolved',
            resolution_note: 'Passed val',
            resolved_by_evaluation: name,
            resolved_by_evaluation_id: 'recorded-id',
          })
        ),
        http.get(mockApiUrl(getGetEvaluationQueryKey, WORKSPACE, name), () =>
          scenario === 'denied'
            ? new HttpResponse(null, { status: 403 })
            : HttpResponse.json({
                workspace: WORKSPACE,
                name,
                id: scenario === 'recreated' ? 'new-id' : 'recorded-id',
                experiment_ids: [group.id],
              })
        ),
        http.get(GROUPS_URL, ({ request }) => {
          const isInsightList = new URL(request.url).searchParams.has('filter[insight_id]');
          if (!isInsightList) {
            membershipRequests();
          }
          return HttpResponse.json({
            data: isInsightList || scenario === 'no visible group' ? [] : [group],
            pagination: pagination(),
          });
        })
      );
      // Always recheck the evaluation identity. Membership can reuse a recent cache entry.
      const client = new QueryClient();
      client.setQueryData(getGetEvaluationQueryKey(WORKSPACE, name), {
        workspace: WORKSPACE,
        name,
        id: 'recorded-id',
        experiment_ids: [group.id],
      });
      client.setQueryData(
        ['experiments-by-id', WORKSPACE, [group.id]],
        new Map([[group.id, group]]),
        { updatedAt: scenario === 'no visible group' ? Date.now() - 120_000 : Date.now() }
      );
      renderInsight(undefined, {
        queryCache: client.getQueryCache(),
        defaultOptions: { queries: { staleTime: 60_000, retry: false } },
      });
      expect(await screen.findByText('Passed val')).toBeInTheDocument();
      if (scenario === 'original') {
        expect(await screen.findByRole('link', { name })).toHaveAttribute(
          'href',
          getEvaluationDetailRoute(WORKSPACE, group.name, name, 'recorded-id')
        );
        expect(membershipRequests).not.toHaveBeenCalled();
      } else {
        expect(await screen.findByText('candidate (evidence unavailable)')).toBeInTheDocument();
        expect(screen.queryByRole('link', { name })).not.toBeInTheDocument();
        if (scenario === 'no visible group') {
          expect(membershipRequests).toHaveBeenCalledOnce();
        }
      }
    }
  );

  it('reports status mutation failures through the Studio toast', async () => {
    server.use(http.patch(INSIGHT_URL, () => new HttpResponse(null, { status: 500 })));
    renderInsight();

    await userEvent.click(await screen.findByRole('button', { name: 'Delete' }));

    expect(await screen.findByText('Failed to update insight.')).toBeInTheDocument();
  });

  it('reopens a resolved insight without launching an experiment', async () => {
    const update = vi.fn();
    server.use(
      http.get(INSIGHT_URL, () => HttpResponse.json({ ...insight, status: 'resolved' })),
      http.patch(INSIGHT_URL, async ({ request }) => {
        update(await request.json());
        return HttpResponse.json(insight);
      })
    );
    renderInsight();

    await userEvent.click(await screen.findByRole('button', { name: 'Reopen' }));

    await waitFor(() => expect(update).toHaveBeenCalledWith({ status: 'open' }));
    expect(screen.queryByRole('button', { name: /run experiment/i })).not.toBeInTheDocument();
    expect(screen.queryByRole('dialog')).not.toBeInTheDocument();
  });

  it('offers Resolve for an open insight and opens the same dialog as the button', async () => {
    renderInsight();

    expect(await screen.findByRole('button', { name: 'Resolve' })).toBeInTheDocument();
    expect(enabledIds()).toEqual(['insight.resolve']);

    act(() =>
      pageActions()
        .find((a) => a.id === 'insight.resolve')!
        .perform()
    );
    expect(await screen.findByRole('dialog')).toBeInTheDocument();
  });

  it('offers Edit resolution and Reopen for a resolved insight', async () => {
    const update = vi.fn();
    server.use(
      http.get(INSIGHT_URL, () => HttpResponse.json({ ...insight, status: 'resolved' })),
      http.patch(INSIGHT_URL, async ({ request }) => {
        update(await request.json());
        return HttpResponse.json(insight);
      })
    );
    renderInsight();

    expect(await screen.findByRole('button', { name: 'Reopen' })).toBeInTheDocument();
    expect(enabledIds()).toEqual(['insight.edit-resolution', 'insight.reopen']);

    act(() =>
      pageActions()
        .find((a) => a.id === 'insight.reopen')!
        .perform()
    );
    await waitFor(() => expect(update).toHaveBeenCalledWith({ status: 'open' }));
  });
});
