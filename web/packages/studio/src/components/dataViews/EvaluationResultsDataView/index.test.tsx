// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import {
  FILTERS_SEARCH_PARAM,
  encodeColumnFiltersParam,
} from '@nemo/common/src/hooks/useStudioDataViewState/columnFiltersParam';
import {
  getGetEvaluationQueryKey,
  getListEvaluationsQueryKey,
} from '@nemo/sdk/generated/platform/evaluations';
import { getListExperimentsQueryKey } from '@nemo/sdk/generated/platform/experiments';
import { EvaluationResultsDataView } from '@studio/components/dataViews/EvaluationResultsDataView';
import { PLATFORM_BASE_URL } from '@studio/constants/environment';
import { ROUTES } from '@studio/constants/routes';
import { mockApiUrl } from '@studio/mocks/mockApiUrl';
import { server } from '@studio/mocks/node';
import { renderRoute, screen, waitFor } from '@studio/tests/util/render';
import { act } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { http, HttpResponse, delay } from 'msw';
import type { ComponentProps } from 'react';
import { useSearchParams } from 'react-router';

vi.mock('use-debounce', () => ({
  useDebounce: (value: unknown) => [value, { cancel: () => {}, flush: () => {} }],
}));

const WORKSPACE = 'default';

const JOBS_URL = `${PLATFORM_BASE_URL}/apis/evals/v2/workspaces/:workspace/evaluate/jobs`;

const mockJobsPage = {
  data: [
    {
      id: 'eval-job-1',
      name: 'my-model-eval',
      workspace: WORKSPACE,
      status: 'completed',
      created_at: '2025-01-01T00:00:00Z',
    },
  ],
  pagination: { page: 1, page_size: 50, current_page_size: 1, total_pages: 1, total_results: 1 },
};

const NOT_AGENT_TRIGGERED = {
  $or: [
    { 'spec.target.format': { $nin: ['generic', 'nemo_agent_toolkit'] } },
    { 'spec.target.format': { $eq: null } },
  ],
};

const renderDataView = (
  props: ComponentProps<typeof EvaluationResultsDataView> = {},
  search = ''
) =>
  renderRoute(undefined, {
    history: `/workspaces/${WORKSPACE}/evaluation/results${search}`,
    routes: [
      {
        path: ROUTES.workspace.evaluationResults,
        element: <EvaluationResultsDataView {...props} />,
      },
    ],
  });

describe('EvaluationResultsDataView filter', () => {
  let sentFilters: Array<string | null>;

  beforeEach(() => {
    sentFilters = [];
    server.use(
      http.get(JOBS_URL, ({ request }) => {
        sentFilters.push(new URL(request.url).searchParams.get('filter'));
        return HttpResponse.json(mockJobsPage);
      })
    );
  });

  afterEach(() => {
    server.resetHandlers();
  });

  it('excludes agent-triggered jobs by target format', async () => {
    renderDataView();

    await waitFor(() => expect(sentFilters.length).toBeGreaterThan(0));
    expect(JSON.parse(sentFilters[0] as string)).toEqual(NOT_AGENT_TRIGGERED);
  });

  it('narrows to one model when scoped to a target', async () => {
    renderDataView({ targetModelName: 'my-model' });

    await waitFor(() => expect(sentFilters.length).toBeGreaterThan(0));
    expect(JSON.parse(sentFilters[0] as string)).toEqual({
      $and: [NOT_AGENT_TRIGGERED, { 'spec.target.name': { $eq: 'my-model' } }],
    });
  });

  it('keeps the exclusion when the user searches by name', async () => {
    renderDataView();
    await waitFor(() => expect(sentFilters.length).toBeGreaterThan(0));

    await userEvent.type(await screen.findByPlaceholderText('Search by name'), 'foo');

    await waitFor(() => {
      const latest = JSON.parse(sentFilters[sentFilters.length - 1] as string);
      expect(latest).toEqual({ $and: [NOT_AGENT_TRIGGERED, { name: { $like: 'foo' } }] });
    });
  });
});

describe('EvaluationResultsDataView experiments', () => {
  const EVALUATIONS_URL = mockApiUrl(getListEvaluationsQueryKey, ':workspace');
  const EVALUATION_URL = mockApiUrl(getGetEvaluationQueryKey, ':workspace', ':name');
  const EXPERIMENTS_URL = mockApiUrl(getListExperimentsQueryKey, ':workspace');

  const emptyPage = {
    data: [],
    pagination: { page: 1, page_size: 50, current_page_size: 0, total_pages: 1, total_results: 0 },
  };
  const publishedTo = (evaluationName: string) => ({
    spec: { publication: { intake: { evaluation_name: evaluationName } } },
  });
  const experimentFilterSearch = `?${FILTERS_SEARCH_PARAM}=${encodeColumnFiltersParam([
    { id: 'experiment', value: 'exp-1' },
  ])}`;

  let sentJobFilters: Array<string | null>;
  let sentEvaluationFilters: Array<string | null>;

  beforeEach(() => {
    sentJobFilters = [];
    sentEvaluationFilters = [];
    server.use(http.get(EXPERIMENTS_URL, () => HttpResponse.json(emptyPage)));
  });

  afterEach(() => {
    server.resetHandlers();
  });

  it('links a run to its experiment and shows a dash when it has none', async () => {
    server.use(
      http.get(JOBS_URL, () =>
        HttpResponse.json({
          ...mockJobsPage,
          data: [
            { ...mockJobsPage.data[0], ...publishedTo('eval-a') },
            { ...mockJobsPage.data[0], id: 'eval-job-2', name: 'unpublished-eval' },
          ],
        })
      ),
      http.get(EVALUATION_URL, () =>
        HttpResponse.json({
          id: 'e1',
          name: 'eval-a',
          workspace: WORKSPACE,
          experiment_ids: ['exp-1'],
          experiments: [{ id: 'exp-1', name: 'nightly' }],
          dataset_name: 'ds',
        })
      )
    );

    renderDataView();

    const link = await screen.findByRole('link', { name: 'nightly' });
    expect(link).toHaveAttribute('href', `/workspaces/${WORKSPACE}/experiment/nightly`);
    // The run that never published has no experiment: a dash, and no second link.
    expect(screen.getAllByRole('link')).toHaveLength(1);
    expect(screen.getByText('—')).toBeInTheDocument();
  });

  it('folds a run in several experiments into one link and a "+N more" chip', async () => {
    server.use(
      http.get(JOBS_URL, () =>
        HttpResponse.json({
          ...mockJobsPage,
          data: [{ ...mockJobsPage.data[0], ...publishedTo('eval-a') }],
        })
      ),
      http.get(EVALUATION_URL, () =>
        HttpResponse.json({
          id: 'e1',
          name: 'eval-a',
          workspace: WORKSPACE,
          experiment_ids: ['exp-1', 'exp-2', 'exp-3'],
          experiments: [
            { id: 'exp-1', name: 'nightly' },
            { id: 'exp-2', name: 'release' },
            { id: 'exp-3', name: 'weekly' },
          ],
          dataset_name: 'ds',
        })
      )
    );

    renderDataView();

    expect(await screen.findByRole('link', { name: 'nightly' })).toBeInTheDocument();
    // One link keeps the row one line tall; the other two are named by the chip.
    expect(screen.queryByRole('link', { name: 'release' })).not.toBeInTheDocument();
    expect(screen.getByTestId('more-experiments')).toHaveTextContent('+2 more');
  });

  it('filters runs to the evaluations of the chosen experiment', async () => {
    server.use(
      http.get(JOBS_URL, ({ request }) => {
        sentJobFilters.push(new URL(request.url).searchParams.get('filter'));
        return HttpResponse.json(mockJobsPage);
      }),
      http.get(EVALUATIONS_URL, ({ request }) => {
        sentEvaluationFilters.push(new URL(request.url).searchParams.get('filter[experiment_id]'));
        return HttpResponse.json({
          ...emptyPage,
          data: [{ name: 'eval-a' }, { name: 'eval-b' }],
        });
      })
    );

    renderDataView({}, experimentFilterSearch);

    await waitFor(() => expect(sentJobFilters.length).toBeGreaterThan(0));
    expect(sentEvaluationFilters[0]).toBe('exp-1');
    // The job list is never queried before the evaluation names are known, so no unfiltered
    // request goes out, and the `experiment` column filter is not sent to the jobs API itself.
    expect(JSON.parse(sentJobFilters[0] as string)).toEqual({
      $and: [
        NOT_AGENT_TRIGGERED,
        {
          $or: [
            { 'spec.publication.intake.evaluation_name': { $in: ['eval-a', 'eval-b'] } },
            { 'spec.publication.intake.evaluation_id': { $in: ['eval-a', 'eval-b'] } },
          ],
        },
      ],
    });
  });

  it('reports a limit instead of filtering runs by only part of a large experiment', async () => {
    server.use(
      http.get(JOBS_URL, ({ request }) => {
        sentJobFilters.push(new URL(request.url).searchParams.get('filter'));
        return HttpResponse.json(mockJobsPage);
      }),
      http.get(EVALUATIONS_URL, () =>
        HttpResponse.json({
          data: [{ name: 'eval-a' }],
          pagination: { ...emptyPage.pagination, current_page_size: 1, total_results: 201 },
        })
      )
    );

    renderDataView({}, experimentFilterSearch);

    expect(await screen.findByText(/too many to filter runs by/)).toBeInTheDocument();
    // The table and its filters stay, so the filter can be cleared without leaving the page.
    expect(screen.getByPlaceholderText('Search by name')).toBeInTheDocument();
    expect(sentJobFilters).toHaveLength(0);
  });

  it('shows no runs, without querying jobs, for an experiment with no evaluations', async () => {
    server.use(
      http.get(JOBS_URL, ({ request }) => {
        sentJobFilters.push(new URL(request.url).searchParams.get('filter'));
        return HttpResponse.json(mockJobsPage);
      }),
      http.get(EVALUATIONS_URL, ({ request }) => {
        sentEvaluationFilters.push(new URL(request.url).searchParams.get('filter[experiment_id]'));
        return HttpResponse.json(emptyPage);
      })
    );

    renderDataView({}, experimentFilterSearch);

    await waitFor(() => expect(sentEvaluationFilters.length).toBeGreaterThan(0));
    await waitFor(() => expect(screen.queryByText('my-model-eval')).not.toBeInTheDocument());
    expect(sentJobFilters).toHaveLength(0);
  });

  describe('switching from an unfiltered list to an experiment', () => {
    const FILTERED_JOB = { ...mockJobsPage.data[0], id: 'eval-job-9', name: 'filtered-run' };

    // Picks the experiment after the unfiltered list has loaded, as the filter menu would.
    const PickExperiment = () => {
      const [, setSearchParams] = useSearchParams();
      return (
        <button
          type="button"
          onClick={() =>
            setSearchParams({
              [FILTERS_SEARCH_PARAM]: encodeColumnFiltersParam([
                { id: 'experiment', value: 'exp-1' },
              ]),
            })
          }
        >
          pick experiment
        </button>
      );
    };
    const renderPicker = () =>
      renderRoute(undefined, {
        history: `/workspaces/${WORKSPACE}/evaluation/results`,
        routes: [
          {
            path: ROUTES.workspace.evaluationResults,
            element: (
              <>
                <PickExperiment />
                <EvaluationResultsDataView />
              </>
            ),
          },
        ],
      });
    const jobsHandler = http.get(JOBS_URL, async ({ request }) => {
      const filtered = new URL(request.url).searchParams.get('filter')?.includes('$in');
      // The filtered page lands after the names do, leaving a window where only stale rows exist.
      if (filtered) {
        await delay(200);
      }
      return HttpResponse.json(filtered ? { ...mockJobsPage, data: [FILTERED_JOB] } : mockJobsPage);
    });

    it('does not show the unfiltered rows while the experiment loads', async () => {
      server.use(
        jobsHandler,
        http.get(EVALUATIONS_URL, async () => {
          await delay(100);
          return HttpResponse.json({ ...emptyPage, data: [{ name: 'eval-a' }] });
        })
      );
      renderPicker();
      expect(await screen.findByText('my-model-eval')).toBeInTheDocument();

      await userEvent.click(screen.getByRole('button', { name: 'pick experiment' }));

      // Neither the names nor the filtered jobs have landed, and once the names do, the previous
      // rows are still all that is cached: none of that time may show the unfiltered rows.
      await waitFor(() => expect(screen.queryByText('my-model-eval')).not.toBeInTheDocument());
      await act(() => delay(150));
      expect(screen.queryByText('my-model-eval')).not.toBeInTheDocument();
      expect(await screen.findByText('filtered-run')).toBeInTheDocument();
      expect(screen.queryByText('my-model-eval')).not.toBeInTheDocument();
    });

    it('replaces the rows with the limit error for an experiment that is too large', async () => {
      server.use(
        jobsHandler,
        http.get(EVALUATIONS_URL, () =>
          HttpResponse.json({
            data: [{ name: 'eval-a' }],
            pagination: { ...emptyPage.pagination, current_page_size: 1, total_results: 201 },
          })
        )
      );
      renderPicker();
      expect(await screen.findByText('my-model-eval')).toBeInTheDocument();

      await userEvent.click(screen.getByRole('button', { name: 'pick experiment' }));

      expect(await screen.findByText(/too many to filter runs by/)).toBeInTheDocument();
      expect(screen.queryByText('my-model-eval')).not.toBeInTheDocument();
    });
  });
});
