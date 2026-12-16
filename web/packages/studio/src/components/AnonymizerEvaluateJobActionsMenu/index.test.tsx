// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import {
  getAnonymizerGetEvaluateJobQueryKey,
  getAnonymizerListEvaluateJobsQueryKey,
} from '@nemo/sdk/generated/anonymizer/anonymizer';
import { HelixJobStatus } from '@nemo/sdk/generated/platform/schema/HelixJobStatus';
import { AnonymizerEvaluateJobActionsMenu } from '@studio/components/AnonymizerEvaluateJobActionsMenu';
import { ROUTES } from '@studio/constants/routes';
import {
  ANONYMIZER_EVALUATE_JOB_URL,
  anonymizerEvaluateJob,
} from '@studio/mocks/handlers/anonymizer';
import { server } from '@studio/mocks/node';
import { renderRoute } from '@studio/tests/util/render';
import { QueryClient } from '@tanstack/react-query';
import { screen, waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { http, HttpResponse } from 'msw';

vi.mock('@studio/components/CommandPalette/pageCommands', () => ({ usePageCommands: vi.fn() }));

const renderMenu = (status: HelixJobStatus, onDeleted?: () => void) =>
  renderRoute(undefined, {
    history: '/workspaces/default/anonymizer/evaluations/my-eval',
    routes: [
      {
        path: ROUTES.workspace.anonymizerEvaluateJob,
        element: (
          <AnonymizerEvaluateJobActionsMenu
            job={anonymizerEvaluateJob('my-eval', 'my-job', status)}
            onDeleted={onDeleted}
          />
        ),
      },
    ],
  });

const chooseAction = async (name: string) => {
  await userEvent.click(screen.getByTestId('quick-actions-menu-trigger'));
  await userEvent.click(await screen.findByRole('menuitem', { name }));
  await screen.findByRole('dialog');
};

describe('AnonymizerEvaluateJobActionsMenu', () => {
  afterEach(() => {
    vi.restoreAllMocks();
  });

  it('cancels the evaluation and refreshes it and the evaluations list', async () => {
    const cancelled = vi.fn();
    server.use(
      http.post(`${ANONYMIZER_EVALUATE_JOB_URL}/cancel`, ({ params }) => {
        cancelled(params.name);
        return HttpResponse.json(
          anonymizerEvaluateJob('my-eval', 'my-job', HelixJobStatus.cancelled)
        );
      })
    );
    const invalidate = vi.spyOn(QueryClient.prototype, 'invalidateQueries');
    renderMenu(HelixJobStatus.active);

    await chooseAction('Cancel');
    const dialog = within(screen.getByRole('dialog'));
    await userEvent.click(dialog.getByRole('button', { name: 'Cancel Anonymizer Evaluation' }));

    await waitFor(() => expect(cancelled).toHaveBeenCalledWith('my-eval'));
    await waitFor(() =>
      expect(invalidate.mock.calls.map(([filters]) => filters?.queryKey)).toEqual(
        expect.arrayContaining([
          getAnonymizerGetEvaluateJobQueryKey('default', 'my-eval'),
          getAnonymizerListEvaluateJobsQueryKey('default'),
        ])
      )
    );
  });

  it('deletes the evaluation and hands control back to the page', async () => {
    const deleted = vi.fn();
    server.use(
      http.delete(ANONYMIZER_EVALUATE_JOB_URL, ({ params }) => {
        deleted(params.name);
        return new HttpResponse(null, { status: 204 });
      })
    );
    const onDeleted = vi.fn();
    renderMenu(HelixJobStatus.completed, onDeleted);

    await chooseAction('Delete');
    const dialog = within(screen.getByRole('dialog'));
    await userEvent.click(dialog.getByRole('button', { name: /^Delete/ }));

    await waitFor(() => expect(onDeleted).toHaveBeenCalled());
    expect(deleted).toHaveBeenCalledWith('my-eval');
  });
});
