// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { getGetEvaluationQueryKey } from '@nemo/sdk/generated/platform/evaluations';
import { HelixJobStatus } from '@nemo/sdk/generated/platform/schema/HelixJobStatus';
import { DetailsPanel } from '@studio/components/evaluation/Jobs/DetailsPanel';
import { PLATFORM_BASE_URL } from '@studio/constants/environment';
import { ROUTE_PARAMS, ROUTES } from '@studio/constants/routes';
import { workspace1 } from '@studio/mocks/entity-store/projects';
import { metricEvaluationJob1 } from '@studio/mocks/evaluation/v1/evaluations';
import { mockApiUrl } from '@studio/mocks/mockApiUrl';
import { server } from '@studio/mocks/node';
import { getExperimentDetailRoute } from '@studio/routes/utils';
import { mockUseParams } from '@studio/tests/util/mockUseParams';
import { renderRoute } from '@studio/tests/util/render';
import { screen, waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { http, HttpResponse } from 'msw';
import { generatePath } from 'react-router';

describe('DetailsPanel', () => {
  beforeEach(() => {
    mockUseParams({
      [ROUTE_PARAMS.workspace]: workspace1.workspace,
      [ROUTE_PARAMS.evaluationJobId]: metricEvaluationJob1.id,
    });
  });
  // Use workspace from workspace1, not name
  const workspace = workspace1.workspace;
  const evaluationJobId = metricEvaluationJob1.id!;
  const testPath = generatePath(ROUTES.workspace.evaluationMetricDetails!, {
    workspace,
    id: evaluationJobId,
  });

  it('renders core details for a completed job', async () => {
    renderRoute(<DetailsPanel evaluationJob={metricEvaluationJob1} />, {
      history: testPath,
      routes: [
        {
          path: ROUTES.workspace.evaluationMetricDetails!,
          element: <DetailsPanel evaluationJob={metricEvaluationJob1} />,
        },
      ],
    });

    // Wait for content to load - Heading and sections
    expect(await screen.findByText('Details')).toBeInTheDocument();

    // Label/value rows
    expect(screen.getByText('Status')).toBeInTheDocument();
    expect(screen.getByText('Created')).toBeInTheDocument();
    expect(screen.getByText('Job ID')).toBeInTheDocument();
    expect(screen.getByText('Model')).toBeInTheDocument();
  });

  it('shows an error banner when the job has failed', async () => {
    const failedJob = {
      ...metricEvaluationJob1,
      status: HelixJobStatus.error,
      error_details: { message: 'The evaluation job failed. Please try again.' },
    };

    renderRoute(<DetailsPanel evaluationJob={failedJob} />, {
      history: testPath,
      routes: [
        {
          path: ROUTES.workspace.evaluationMetricDetails!,
          element: <DetailsPanel evaluationJob={failedJob} />,
        },
      ],
    });

    expect(
      await screen.findByText('The evaluation job failed. Please try again.')
    ).toBeInTheDocument();
  });

  it('explains a failed run with the evaluator rollup instead of the exit code', async () => {
    const failedRun = {
      ...metricEvaluationJob1,
      status: HelixJobStatus.error,
      error_details: { message: 'Job exited with code 1' },
      status_details: {
        message: 'Job exited with code 1',
        evaluation: {
          unit: 'rows',
          total: 2,
          errored: 2,
          scored: 0,
          failed: true,
          message: 'No usable scores across 2 rows (2 reported errors).',
        },
      },
    };

    renderRoute(<DetailsPanel evaluationJob={failedRun} />, {
      history: testPath,
      routes: [
        {
          path: ROUTES.workspace.evaluationMetricDetails!,
          element: <DetailsPanel evaluationJob={failedRun} />,
        },
      ],
    });

    expect(
      await screen.findByText('No usable scores across 2 rows (2 reported errors).')
    ).toBeInTheDocument();
    // The exit-code text survives only in the Status Details row, not as a second banner.
    expect(screen.getAllByText('Job exited with code 1')).toHaveLength(1);
  });

  it('warns about a completed run whose rows only partly scored', async () => {
    const partialRun = {
      ...metricEvaluationJob1,
      status_details: {
        evaluation: {
          unit: 'rows',
          total: 28,
          errored: 3,
          scored: 25,
          failed: false,
          message: '25 of 28 rows scored; 3 reported errors.',
        },
      },
    };

    renderRoute(<DetailsPanel evaluationJob={partialRun} />, {
      history: testPath,
      routes: [
        {
          path: ROUTES.workspace.evaluationMetricDetails!,
          element: <DetailsPanel evaluationJob={partialRun} />,
        },
      ],
    });

    expect(await screen.findByText('25 of 28 rows scored; 3 reported errors.')).toBeInTheDocument();
    expect(screen.queryByText('Job exited with code 1')).not.toBeInTheDocument();
  });

  describe('cancel', () => {
    const activeJob = { ...metricEvaluationJob1, status: HelixJobStatus.active };
    const cancelUrl = `${PLATFORM_BASE_URL}/apis/evals/v2/workspaces/:workspace/evaluate/jobs/:name/cancel`;

    const openDialog = async () => {
      const user = userEvent.setup();
      renderRoute(<DetailsPanel evaluationJob={activeJob} />, {
        history: testPath,
        routes: [
          {
            path: ROUTES.workspace.evaluationMetricDetails!,
            element: <DetailsPanel evaluationJob={activeJob} />,
          },
        ],
      });
      await user.click(await screen.findByRole('button', { name: 'Cancel Job' }));
      const dialog = await screen.findByRole('dialog');
      return { user, dialog };
    };

    afterEach(() => {
      server.resetHandlers();
    });

    it('asks before cancelling, then requests cancellation', async () => {
      let posts = 0;
      server.use(
        http.post(cancelUrl, () => {
          posts += 1;
          return HttpResponse.json(activeJob);
        })
      );

      const { user, dialog } = await openDialog();

      expect(
        within(dialog).getByText(`Cancel evaluation job '${activeJob.name}'?`)
      ).toBeInTheDocument();
      expect(posts).toBe(0);

      await user.click(within(dialog).getByRole('button', { name: 'Cancel Evaluation Job' }));

      expect(await screen.findByTestId('mock-toast-success')).toHaveTextContent(
        'Job cancellation requested'
      );
      await waitFor(() => expect(screen.queryByRole('dialog')).not.toBeInTheDocument());
      expect(posts).toBe(1);
    });

    it('closes and shows the API detail as an error toast when cancelling fails', async () => {
      server.use(
        http.post(cancelUrl, () =>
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

    it('offers no Cancel Job button once the job has finished', async () => {
      renderRoute(<DetailsPanel evaluationJob={metricEvaluationJob1} />, {
        history: testPath,
        routes: [
          {
            path: ROUTES.workspace.evaluationMetricDetails!,
            element: <DetailsPanel evaluationJob={metricEvaluationJob1} />,
          },
        ],
      });

      expect(await screen.findByText('Details')).toBeInTheDocument();
      expect(screen.queryByRole('button', { name: 'Cancel Job' })).not.toBeInTheDocument();
    });
  });

  describe('experiments', () => {
    const publishedRun = {
      ...metricEvaluationJob1,
      spec: {
        ...metricEvaluationJob1.spec,
        publication: { intake: { evaluation_name: 'eval-a' } },
      },
    };
    // A job stored before `evaluation_id` was renamed to `evaluation_name`.
    const legacyPublishedRun = {
      ...metricEvaluationJob1,
      spec: {
        ...metricEvaluationJob1.spec,
        publication: { intake: { evaluation_id: 'eval-a' } },
      },
    } as unknown as typeof metricEvaluationJob1;
    const evaluationWith = (experiments: Array<{ id: string; name: string }>) =>
      http.get(mockApiUrl(getGetEvaluationQueryKey, ':workspace', ':name'), () =>
        HttpResponse.json({
          id: 'e1',
          name: 'eval-a',
          workspace,
          experiment_ids: experiments.map((experiment) => experiment.id),
          experiments,
          dataset_name: 'ds',
        })
      );
    const renderPanel = (job: typeof metricEvaluationJob1) =>
      renderRoute(<DetailsPanel evaluationJob={job} />, {
        history: testPath,
        routes: [
          {
            path: ROUTES.workspace.evaluationMetricDetails!,
            element: <DetailsPanel evaluationJob={job} />,
          },
        ],
      });

    afterEach(() => {
      server.resetHandlers();
    });

    it('links to the experiment the run was published under', async () => {
      server.use(evaluationWith([{ id: 'exp-1', name: 'nightly' }]));

      renderPanel(publishedRun);

      const link = await screen.findByRole('link', { name: 'nightly' });
      expect(link).toHaveAttribute('href', getExperimentDetailRoute(workspace, 'nightly'));
      expect(screen.getByText('Experiment')).toBeInTheDocument();
    });

    it('still links the experiment for a job stored with the legacy evaluation_id key', async () => {
      server.use(evaluationWith([{ id: 'exp-1', name: 'nightly' }]));

      renderPanel(legacyPublishedRun);

      expect(await screen.findByRole('link', { name: 'nightly' })).toBeInTheDocument();
    });

    it('links every experiment of an evaluation that belongs to several', async () => {
      server.use(
        evaluationWith([
          { id: 'exp-1', name: 'nightly' },
          { id: 'exp-2', name: 'release' },
        ])
      );

      renderPanel(publishedRun);

      expect(await screen.findByRole('link', { name: 'nightly' })).toBeInTheDocument();
      expect(screen.getByRole('link', { name: 'release' })).toBeInTheDocument();
      expect(screen.getByText('Experiments')).toBeInTheDocument();
    });

    it('shows no experiment row for a run that was not published to an evaluation', async () => {
      renderPanel(metricEvaluationJob1);

      expect(await screen.findByText('Details')).toBeInTheDocument();
      expect(screen.queryByText('Experiment')).not.toBeInTheDocument();
      expect(screen.queryByText('Experiments')).not.toBeInTheDocument();
    });

    it('shows no experiment row when the published evaluation has no experiments', async () => {
      server.use(evaluationWith([]));

      renderPanel(publishedRun);

      expect(await screen.findByText('Details')).toBeInTheDocument();
      expect(screen.queryByText('Experiment')).not.toBeInTheDocument();
    });
  });

  it('renders reload state when evaluationJob is undefined', async () => {
    renderRoute(<DetailsPanel evaluationJob={undefined} />, {
      history: testPath,
      routes: [
        {
          path: ROUTES.workspace.evaluationMetricDetails!,
          element: <DetailsPanel evaluationJob={undefined} />,
        },
      ],
    });

    expect(await screen.findByText('Failed to Load Job')).toBeInTheDocument();
    expect(screen.getByText('Unable to load job. Please try again.')).toBeInTheDocument();

    // Verify reload and launch buttons are present
    expect(screen.getByRole('button', { name: /Reload Job/i })).toBeInTheDocument();
    expect(screen.getByRole('button', { name: /Launch Evaluation/i })).toBeInTheDocument();
  });
});
