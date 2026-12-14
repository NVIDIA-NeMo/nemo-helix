// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { downloadPayload } from '@nemo/common/src/utils/download';
import { getCompassGetInsightQueryKey } from '@nemo/sdk/generated/compass/compass-insights';
import { getGetEvaluationQueryKey } from '@nemo/sdk/generated/platform/evaluations';
import {
  getGetExperimentQueryKey,
  getListEvaluationSessionsQueryKey,
} from '@nemo/sdk/generated/platform/experiments';
import type { EvaluationResponse, ExperimentResponse } from '@nemo/sdk/generated/platform/schema';
import { usePageCommands } from '@studio/components/CommandPalette/pageCommands';
import { ROUTES } from '@studio/constants/routes';
import { mockApiUrl } from '@studio/mocks/mockApiUrl';
import { server } from '@studio/mocks/node';
import { EvaluationDetailRoute } from '@studio/routes/EvaluationDetailRoute';
import { getEvaluationDetailRoute } from '@studio/routes/utils';
import { renderRoute, screen } from '@studio/tests/util/render';
import { act, waitFor } from '@testing-library/react';
import { http, HttpResponse } from 'msw';

vi.hoisted(() => {
  vi.stubEnv('VITE_FF_OPTIMIZER_ENABLED', 'true');
});

vi.mock('@studio/components/CommandPalette/pageCommands', () => ({ usePageCommands: vi.fn() }));
vi.mock('@nemo/common/src/utils/download', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@nemo/common/src/utils/download')>()),
  downloadPayload: vi.fn(() => true),
}));

const pageActions = () => vi.mocked(usePageCommands).mock.lastCall?.[0] ?? [];
const enabledCommandIds = () =>
  pageActions()
    .filter((action) => action.enabled !== false)
    .map((action) => action.id);

const WORKSPACE = 'test-workspace';
const GROUP_NAME = 'test-group';
const EVALUATION_NAME = 'test-evaluation';

const evaluation = {
  id: 'evaluation-id',
  name: EVALUATION_NAME,
  workspace: WORKSPACE,
  experiment_group_id: 'group-id',
  dataset_name: 'dataset',
  description: 'Evaluation description',
} satisfies Partial<EvaluationResponse>;

const group = {
  id: 'group-id',
  name: GROUP_NAME,
  workspace: WORKSPACE,
  insight_id: 'insight-id',
  default_sort: '-created_at',
  evaluation_count: 0,
} satisfies Partial<ExperimentResponse>;

describe('EvaluationDetailRoute with Optimizer enabled', () => {
  it.each([true, false])(
    'verifies the recorded evaluation before showing results: %s',
    async (original) => {
      const listSessions = vi.fn(() =>
        HttpResponse.json({
          data: [],
          pagination: {
            page: 1,
            page_size: 25,
            current_page_size: 0,
            total_pages: 0,
            total_results: 0,
          },
        })
      );
      server.use(
        http.get(mockApiUrl(getGetEvaluationQueryKey, ':workspace', ':name'), () =>
          HttpResponse.json({
            ...evaluation,
            id: original ? evaluation.id : 'replacement-id',
            experiment_ids: [group.id],
          })
        ),
        http.get(mockApiUrl(getGetExperimentQueryKey, ':workspace', ':name'), () =>
          HttpResponse.json({ ...group, insight_id: null })
        ),
        http.get(mockApiUrl(getListEvaluationSessionsQueryKey, ':workspace', ':name'), listSessions)
      );

      renderRoute(<EvaluationDetailRoute />, {
        history: getEvaluationDetailRoute(WORKSPACE, GROUP_NAME, EVALUATION_NAME, evaluation.id),
        routes: [{ path: ROUTES.workspace.evaluationDetail, element: <EvaluationDetailRoute /> }],
      });

      if (original) {
        expect(await screen.findByText('Test cases')).toBeInTheDocument();
      } else {
        expect(await screen.findByText('Recorded evaluation unavailable')).toBeInTheDocument();
        expect(screen.queryByText('Test cases')).not.toBeInTheDocument();
        expect(listSessions).not.toHaveBeenCalled();
      }
    }
  );

  it('renders the originating insight description instead of relabeling the evaluation description', async () => {
    server.use(
      http.get(mockApiUrl(getGetEvaluationQueryKey, ':workspace', ':name'), () =>
        HttpResponse.json(evaluation)
      ),
      http.get(mockApiUrl(getGetExperimentQueryKey, ':workspace', ':name'), () =>
        HttpResponse.json(group)
      ),
      http.get(mockApiUrl(getListEvaluationSessionsQueryKey, ':workspace', ':name'), () =>
        HttpResponse.json({
          data: [],
          pagination: {
            page: 1,
            page_size: 25,
            current_page_size: 0,
            total_pages: 0,
            total_results: 0,
          },
        })
      ),
      http.get(mockApiUrl(getCompassGetInsightQueryKey, ':workspace', ':insightId'), () =>
        HttpResponse.json({
          id: 'insight-id',
          name: 'insight',
          title: 'Insight',
          description: 'Actual insight description',
          agent: 'agent',
          status: 'open',
          evidence: [],
        })
      )
    );

    renderRoute(<EvaluationDetailRoute />, {
      history: `/workspaces/${WORKSPACE}/experiment/${GROUP_NAME}/${EVALUATION_NAME}`,
      routes: [
        {
          path: ROUTES.workspace.evaluationDetail,
          element: <EvaluationDetailRoute />,
        },
      ],
    });

    expect(await screen.findByText('Actual insight description')).toBeInTheDocument();
    expect(screen.getByText('Insight description')).toBeInTheDocument();
    expect(screen.queryByText('Evaluation description')).not.toBeInTheDocument();
    expect(screen.getByRole('link', { name: /originating insight/i })).toHaveAttribute(
      'href',
      `/workspaces/${WORKSPACE}/optimizer/insight-id`
    );
  });

  it('shows the total evaluation cost in the header', async () => {
    server.use(
      http.get(mockApiUrl(getGetEvaluationQueryKey, ':workspace', ':name'), () =>
        HttpResponse.json({ ...evaluation, cost_usd: { sum: 1.5, mean: 0.5, count: 3 } })
      ),
      http.get(mockApiUrl(getGetExperimentQueryKey, ':workspace', ':name'), () =>
        HttpResponse.json(group)
      ),
      http.get(mockApiUrl(getListEvaluationSessionsQueryKey, ':workspace', ':name'), () =>
        HttpResponse.json({
          data: [],
          pagination: {
            page: 1,
            page_size: 25,
            current_page_size: 0,
            total_pages: 0,
            total_results: 0,
          },
        })
      ),
      http.get(mockApiUrl(getCompassGetInsightQueryKey, ':workspace', ':insightId'), () =>
        HttpResponse.json({ id: 'insight-id', name: 'insight', title: 'Insight', evidence: [] })
      )
    );

    renderRoute(<EvaluationDetailRoute />, {
      history: `/workspaces/${WORKSPACE}/experiment/${GROUP_NAME}/${EVALUATION_NAME}`,
      routes: [{ path: ROUTES.workspace.evaluationDetail, element: <EvaluationDetailRoute /> }],
    });

    expect(await screen.findByText('$1.50')).toBeInTheDocument();
  });
});

describe('EvaluationDetailRoute experiments', () => {
  const renderWith = async (evaluationResponse: Partial<EvaluationResponse>) => {
    server.use(
      http.get(mockApiUrl(getGetEvaluationQueryKey, ':workspace', ':name'), () =>
        HttpResponse.json({ ...evaluation, ...evaluationResponse })
      ),
      http.get(mockApiUrl(getGetExperimentQueryKey, ':workspace', ':name'), () =>
        HttpResponse.json({ ...group, insight_id: undefined })
      ),
      http.get(mockApiUrl(getListEvaluationSessionsQueryKey, ':workspace', ':name'), () =>
        HttpResponse.json({
          data: [],
          pagination: {
            page: 1,
            page_size: 25,
            current_page_size: 0,
            total_pages: 0,
            total_results: 0,
          },
        })
      )
    );

    renderRoute(<EvaluationDetailRoute />, {
      history: `/workspaces/${WORKSPACE}/experiment/${GROUP_NAME}/${EVALUATION_NAME}`,
      routes: [{ path: ROUTES.workspace.evaluationDetail, element: <EvaluationDetailRoute /> }],
    });
  };

  it('links each experiment the evaluation belongs to', async () => {
    await renderWith({
      experiment_ids: ['group-id', 'other-id'],
      experiments: [
        { id: 'group-id', name: GROUP_NAME },
        { id: 'other-id', name: 'other-experiment' },
      ],
    });

    const other = await screen.findByRole('link', { name: 'other-experiment' });
    expect(other).toHaveAttribute('href', `/workspaces/${WORKSPACE}/experiment/other-experiment`);
    expect(screen.getByText('Experiments')).toBeInTheDocument();
  });

  it('shows no experiment row when the evaluation resolves to no experiments', async () => {
    await renderWith({ experiment_ids: ['group-id'], experiments: [] });

    expect(await screen.findByText('Evaluation description')).toBeInTheDocument();
    expect(screen.queryByText('Experiment')).not.toBeInTheDocument();
    expect(screen.queryByText('Experiments')).not.toBeInTheDocument();
  });

  it('offers the header downloads in the command palette once there are test cases', async () => {
    await renderWith({ experiment_ids: ['group-id'], run_count: 2 });

    await waitFor(() =>
      expect(enabledCommandIds()).toEqual([
        'evaluation.download-json',
        'evaluation.download-jsonl',
        'evaluation.download-csv',
      ])
    );
    act(() =>
      pageActions()
        .find((action) => action.id === 'evaluation.download-csv')!
        .perform()
    );
    await waitFor(() =>
      expect(downloadPayload).toHaveBeenCalledWith(
        expect.objectContaining({ csv: expect.any(Array) }),
        `${EVALUATION_NAME}-results`,
        'csv'
      )
    );
  });

  it('offers no downloads while the evaluation has no test cases', async () => {
    await renderWith({ experiment_ids: ['group-id'] });

    expect(await screen.findByText('Evaluation description')).toBeInTheDocument();
    expect(enabledCommandIds()).toEqual([]);
  });
});
