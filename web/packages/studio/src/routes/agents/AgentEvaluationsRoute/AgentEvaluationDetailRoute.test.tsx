// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { downloadPayload } from '@nemo/common/src/utils/download';
import { usePageCommands } from '@studio/components/CommandPalette/pageCommands';
import { PLATFORM_BASE_URL } from '@studio/constants/environment';
import { ROUTES } from '@studio/constants/routes';
import { workspace1 } from '@studio/mocks/entity-store/projects';
import { server } from '@studio/mocks/node';
import { AgentEvaluationDetailRoute } from '@studio/routes/agents/AgentEvaluationsRoute';
import { getAgentEvaluationDetailRoute } from '@studio/routes/utils';
import { renderRoute, screen, waitFor, within } from '@studio/tests/util/render';
import { act } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { http, HttpResponse } from 'msw';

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

const workspace = workspace1.workspace;
const JOB_NAME = 'eval-gym-run';

const completedJob = {
  name: JOB_NAME,
  workspace,
  status: 'completed',
  created_at: '2026-08-01T00:00:00Z',
  updated_at: '2026-08-01T00:05:00Z',
  spec: { target: { kind: 'agent', agent: { name: 'my-agent' } }, tasks: [{}] },
};

const renderDetail = () =>
  renderRoute(<AgentEvaluationDetailRoute />, {
    history: getAgentEvaluationDetailRoute(workspace, JOB_NAME),
    routes: [
      { path: ROUTES.workspace.agentEvaluationDetail, element: <AgentEvaluationDetailRoute /> },
    ],
  });

describe('AgentEvaluationDetailRoute', () => {
  it('renders the not-found state when the job lookup returns null', async () => {
    // Default MSW handler returns ``{ data: [] }`` for the list endpoint;
    // there's no handler for the single-job GET, so MSW falls through to a
    // 404 → fetchAgentEvalJob resolves to null → not-found UI.
    renderRoute(<AgentEvaluationDetailRoute />, {
      history: getAgentEvaluationDetailRoute(workspace, 'eval-missing'),
      routes: [
        { path: ROUTES.workspace.agentEvaluationDetail, element: <AgentEvaluationDetailRoute /> },
      ],
    });
    expect(await screen.findByText('Evaluation not found')).toBeInTheDocument();
  });

  it('shows step links for the evaluation job ID and attempt, not its display name', async () => {
    const jobsBase = `${PLATFORM_BASE_URL}/apis/jobs/v2/workspaces/${workspace}/jobs/job-id`;
    const attempt = 'attempt-2';
    const url = 'https://compute.example/runs/42';
    server.use(
      http.get(
        `${PLATFORM_BASE_URL}/apis/evals/v2/workspaces/${workspace}/agent-evaluate/jobs/${JOB_NAME}`,
        () => HttpResponse.json({ ...completedJob, id: 'job-id', attempt_id: attempt })
      ),
      http.get(`${jobsBase}/attempts`, () => HttpResponse.json({ data: [{ id: attempt }] })),
      http.get(`${jobsBase}/attempts/${attempt}/steps`, () =>
        HttpResponse.json({
          data: [
            { id: 'step-id', name: 'score', status_details: { links: [{ label: 'Run', url }] } },
          ],
          pagination: { total_pages: 1 },
        })
      )
    );
    renderDetail();
    expect(
      await screen.findByRole('link', { name: /Run: score \(compute\.example\)/ })
    ).toHaveAttribute('href', url);
  });

  describe('cost', () => {
    const publishedJob = {
      ...completedJob,
      spec: { ...completedJob.spec, publication: { intake: { evaluation_id: 'published-eval' } } },
    };

    const serveJob = (cost: unknown) =>
      server.use(
        http.get(
          `${PLATFORM_BASE_URL}/apis/evals/v2/workspaces/${workspace}/agent-evaluate/jobs/${JOB_NAME}`,
          () => HttpResponse.json(publishedJob)
        ),
        http.get(
          `${PLATFORM_BASE_URL}/apis/intake/v2/workspaces/${workspace}/evaluations/published-eval`,
          () =>
            HttpResponse.json({
              name: 'published-eval',
              workspace,
              ...(cost ? { cost_usd: cost } : {}),
            })
        )
      );

    it('shows the total cost of the published evaluation', async () => {
      serveJob({ sum: 0.42, mean: 0.14, count: 3 });
      renderDetail();
      expect(await screen.findByText('$0.42')).toBeInTheDocument();
    });

    it('shows a dash when no cost was reported', async () => {
      serveJob(undefined);
      renderDetail();
      expect(await screen.findByText('Cost')).toBeInTheDocument();
      expect(screen.queryByText(/^\$/)).not.toBeInTheDocument();
    });
  });

  describe('run outcome', () => {
    const failedJob = {
      ...completedJob,
      status: 'error',
      error_details: { message: 'Job exited with code 1' },
      status_details: {
        message: 'Job exited with code 1',
        evaluation: {
          unit: 'trials',
          total: 3,
          errored: 3,
          scored: 0,
          failed: true,
          message: 'No usable scores across 3 trials (3 reported errors).',
        },
      },
    };

    beforeEach(() => {
      server.use(
        http.get(
          `${PLATFORM_BASE_URL}/apis/evals/v2/workspaces/${workspace}/agent-evaluate/jobs/${JOB_NAME}`,
          () => HttpResponse.json(failedJob)
        ),
        http.get(
          `${PLATFORM_BASE_URL}/apis/evals/v2/workspaces/${workspace}/agent-eval-results/${JOB_NAME}`,
          () =>
            HttpResponse.json({
              name: JOB_NAME,
              workspace,
              id: 'r1',
              job_id: JOB_NAME,
              bundle_ref: `${workspace}/bundle-fs#results/attempt-1`,
              created_at: '2026-08-01T00:05:00Z',
              updated_at: '2026-08-01T00:05:00Z',
              scores: {
                scores: [
                  { name: 'output-score.match', score_type: 'range', count: 0, nan_count: 3 },
                ],
              },
              summary: {
                task_count: 3,
                trial_count: 3,
                score_count: 3,
                error_count: 3,
                metric_coverage: {
                  'output-score': { match: { total: 3, scored: 0, failed: 3, missing: 0 } },
                },
              },
            })
        )
      );
    });

    it('explains the failure with the evaluator rollup and shows per-output coverage', async () => {
      renderDetail();
      expect(
        await screen.findByText('No usable scores across 3 trials (3 reported errors).')
      ).toBeInTheDocument();
      // The exit code no longer appears as the "Response": the rollup already explains the run.
      expect(screen.queryByText('Job exited with code 1')).not.toBeInTheDocument();
      expect(await screen.findByText('0/3 scored')).toBeInTheDocument();
      expect(screen.getByText('3 failed')).toBeInTheDocument();
      expect(
        screen.getByText('3 trials across 3 tasks; 3 trials reported errors.')
      ).toBeInTheDocument();
    });
  });

  describe('Gym runner scores', () => {
    beforeEach(() => {
      server.use(
        http.get(
          `${PLATFORM_BASE_URL}/apis/evals/v2/workspaces/${workspace}/agent-evaluate/jobs/${JOB_NAME}`,
          () => HttpResponse.json(completedJob)
        ),
        http.get(
          `${PLATFORM_BASE_URL}/apis/evals/v2/workspaces/${workspace}/agent-eval-results/${JOB_NAME}`,
          () =>
            HttpResponse.json({
              name: JOB_NAME,
              workspace,
              id: 'r1',
              job_id: JOB_NAME,
              bundle_ref: `${workspace}/bundle-fs#results/attempt-1`,
              created_at: '2026-08-01T00:05:00Z',
              updated_at: '2026-08-01T00:05:00Z',
              scores: {
                scores: [
                  {
                    name: 'exact_match.exact_match',
                    score_type: 'range',
                    mean: 0.6,
                    count: 10,
                    nan_count: 0,
                  },
                  {
                    name: 'runner.gym.pass@1',
                    score_type: 'scalar',
                    value: 60.0,
                    nan_count: 0,
                  },
                ],
              },
            })
        )
      );
    });

    it('shows native and runner scores in separate sections', async () => {
      renderDetail();
      // Native score shown without a section heading
      expect(await screen.findByText('exact_match')).toBeInTheDocument();
      // Runner section heading appears
      expect(screen.getByText('Runner Scores')).toBeInTheDocument();
      // Runner score label shown (displayMetricName strips the leading "runner." segment)
      expect(screen.getByText('gym.pass@1')).toBeInTheDocument();
    });

    it('does not show the Runner metrics section when there are no runner scores', async () => {
      server.use(
        http.get(
          `${PLATFORM_BASE_URL}/apis/evals/v2/workspaces/${workspace}/agent-eval-results/${JOB_NAME}`,
          () =>
            HttpResponse.json({
              name: JOB_NAME,
              workspace,
              id: 'r1',
              job_id: JOB_NAME,
              bundle_ref: `${workspace}/bundle-fs#results/attempt-1`,
              created_at: '2026-08-01T00:05:00Z',
              updated_at: '2026-08-01T00:05:00Z',
              scores: {
                scores: [
                  {
                    name: 'exact_match.exact_match',
                    score_type: 'range',
                    mean: 0.6,
                    count: 10,
                    nan_count: 0,
                  },
                ],
              },
            })
        )
      );
      renderDetail();
      expect(await screen.findByText('exact_match')).toBeInTheDocument();
      expect(screen.queryByText('Runner Scores')).not.toBeInTheDocument();
    });
  });

  describe('cancel', () => {
    const jobUrl = `${PLATFORM_BASE_URL}/apis/evals/v2/workspaces/${workspace}/agent-evaluate/jobs/${JOB_NAME}`;

    const openDialog = async () => {
      server.use(http.get(jobUrl, () => HttpResponse.json({ ...completedJob, status: 'active' })));
      const user = userEvent.setup();
      renderDetail();
      await user.click(await screen.findByRole('button', { name: 'Cancel Job' }));
      const dialog = await screen.findByRole('dialog');
      return { user, dialog };
    };

    it('asks before cancelling, then cancels the job', async () => {
      let posts = 0;
      server.use(
        http.post(`${jobUrl}/cancel`, () => {
          posts += 1;
          return HttpResponse.json({ ...completedJob, status: 'cancelling' });
        })
      );

      const { user, dialog } = await openDialog();

      expect(within(dialog).getByText(`Cancel evaluation job '${JOB_NAME}'?`)).toBeInTheDocument();
      expect(posts).toBe(0);

      await user.click(within(dialog).getByRole('button', { name: 'Cancel Evaluation Job' }));

      expect(await screen.findByTestId('mock-toast-success')).toHaveTextContent('Job cancelled');
      await waitFor(() => expect(screen.queryByRole('dialog')).not.toBeInTheDocument());
      expect(posts).toBe(1);
    });

    it('offers cancelling in the command palette while the job runs', async () => {
      server.use(http.get(jobUrl, () => HttpResponse.json({ ...completedJob, status: 'active' })));
      renderDetail();
      await screen.findByRole('button', { name: 'Cancel Job' });

      expect(enabledCommandIds()).toEqual(['evaluation.cancel']);
      act(() =>
        pageActions()
          .find((action) => action.id === 'evaluation.cancel')!
          .perform()
      );
      expect(await screen.findByText(`Cancel evaluation job '${JOB_NAME}'?`)).toBeInTheDocument();
    });

    it('closes and shows the API detail as an error toast when cancelling fails', async () => {
      server.use(
        http.post(`${jobUrl}/cancel`, () =>
          HttpResponse.json({ detail: 'Job is already finishing' }, { status: 409 })
        )
      );

      const { user, dialog } = await openDialog();
      await user.click(within(dialog).getByRole('button', { name: 'Cancel Evaluation Job' }));

      expect(await screen.findByTestId('mock-toast-error')).toHaveTextContent(
        'Job is already finishing'
      );
      await waitFor(() => expect(screen.queryByRole('dialog')).not.toBeInTheDocument());
    });
  });

  it('offers the header downloads in the command palette once the scores load', async () => {
    server.use(
      http.get(
        `${PLATFORM_BASE_URL}/apis/evals/v2/workspaces/${workspace}/agent-evaluate/jobs/${JOB_NAME}`,
        () => HttpResponse.json(completedJob)
      ),
      http.get(
        `${PLATFORM_BASE_URL}/apis/evals/v2/workspaces/${workspace}/agent-eval-results/${JOB_NAME}`,
        () =>
          HttpResponse.json({
            name: JOB_NAME,
            workspace,
            id: 'r1',
            job_id: JOB_NAME,
            created_at: '2026-08-01T00:05:00Z',
            updated_at: '2026-08-01T00:05:00Z',
            scores: {
              scores: [{ name: 'exact_match.exact_match', score_type: 'range', mean: 0.6 }],
            },
          })
      )
    );
    renderDetail();

    expect(await screen.findByText('exact_match')).toBeInTheDocument();
    expect(enabledCommandIds()).toEqual([
      'evaluation.download-json',
      'evaluation.download-jsonl',
      'evaluation.download-csv',
    ]);
    act(() =>
      pageActions()
        .find((action) => action.id === 'evaluation.download-json')!
        .perform()
    );
    await waitFor(() =>
      expect(downloadPayload).toHaveBeenCalledWith(
        expect.objectContaining({ json: expect.anything() }),
        `${JOB_NAME}-results`,
        'json'
      )
    );
  });
});
