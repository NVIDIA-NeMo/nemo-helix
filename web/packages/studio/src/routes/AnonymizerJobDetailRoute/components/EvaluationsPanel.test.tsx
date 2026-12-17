// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import type { EvaluateJob } from '@nemo/sdk/generated/anonymizer/schema';
import { HelixJobStatus } from '@nemo/sdk/generated/anonymizer/schema/HelixJobStatus';
import { ROUTES } from '@studio/constants/routes';
import {
  ANONYMIZER_EVALUATE_JOBS_URL,
  anonymizerEvaluateJob,
  anonymizerEvaluateJobHandlers,
} from '@studio/mocks/handlers/anonymizer';
import { server } from '@studio/mocks/node';
import { EvaluationsPanel } from '@studio/routes/AnonymizerJobDetailRoute/components/EvaluationsPanel';
import { getAnonymizerEvaluateJobRoute, getAnonymizerJobRoute } from '@studio/routes/utils';
import { LOCATION_DISPLAY_TEST_ID } from '@studio/tests/util/constants';
import { LocationDisplay } from '@studio/tests/util/LocationDisplay';
import { renderRoute, screen, waitFor } from '@studio/tests/util/render';
import userEvent from '@testing-library/user-event';
import { http, HttpResponse } from 'msw';

const renderPanel = (jobs: EvaluateJob[]) => {
  server.use(...anonymizerEvaluateJobHandlers(() => jobs));
  return renderRoute(undefined, {
    history: getAnonymizerJobRoute('default', 'my-job'),
    routes: [
      {
        path: ROUTES.workspace.anonymizerJob,
        element: <EvaluationsPanel workspace="default" runJobName="my-job" />,
      },
      { path: ROUTES.workspace.anonymizerEvaluateJob, element: <LocationDisplay /> },
    ],
  });
};

describe('EvaluationsPanel', () => {
  it("lists only this run's evaluations and opens one on click", async () => {
    renderPanel([
      anonymizerEvaluateJob('eval-a', 'my-job'),
      anonymizerEvaluateJob('eval-b', 'my-job', HelixJobStatus.active),
      anonymizerEvaluateJob('eval-other', 'other-job'),
    ]);

    expect(await screen.findByText('eval-a')).toBeInTheDocument();
    expect(screen.getByText('Evaluations')).toBeInTheDocument();
    expect(screen.getByText('eval-b')).toBeInTheDocument();
    expect(screen.queryByText('eval-other')).not.toBeInTheDocument();

    await userEvent.click(screen.getByText('eval-a'));
    expect(await screen.findByTestId(LOCATION_DISPLAY_TEST_ID)).toHaveTextContent(
      getAnonymizerEvaluateJobRoute('default', 'eval-a')
    );
  });

  it('renders nothing when the run has no evaluations', async () => {
    renderPanel([anonymizerEvaluateJob('eval-other', 'other-job')]);

    expect(screen.getByText('Evaluations')).toBeInTheDocument();
    await waitFor(() => expect(screen.queryByText('Evaluations')).not.toBeInTheDocument());
  });

  it('goes back a page when the evaluations on a later page are gone', async () => {
    const firstPage = Array.from({ length: 10 }, (_, i) =>
      anonymizerEvaluateJob(`eval-${i}`, 'my-job')
    );
    renderPanel(firstPage);
    server.use(
      http.get(ANONYMIZER_EVALUATE_JOBS_URL, ({ request }) => {
        const page = Number(new URL(request.url).searchParams.get('page'));
        const data = page === 1 ? firstPage : [];
        return HttpResponse.json({
          data,
          pagination: {
            page,
            page_size: 10,
            current_page_size: data.length,
            total_pages: 2,
            total_results: page === 1 ? 11 : 10,
          },
        });
      })
    );
    await userEvent.click(await screen.findByRole('button', { name: /next page/i }));

    await waitFor(() =>
      expect(screen.getByRole('button', { name: /previous page/i })).toHaveAttribute(
        'aria-disabled',
        'true'
      )
    );
    expect(screen.getByText('eval-0')).toBeInTheDocument();
  });
});
