// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { DEFAULT_WORKSPACE } from '@nemo/common/src/models/constants';
import { getListEvaluationsQueryKey } from '@nemo/sdk/generated/platform/evaluations';
import {
  getGetExperimentQueryKey,
  getListExperimentsQueryKey,
  useGetExperiment,
  useListExperiments,
} from '@nemo/sdk/generated/platform/experiments';
import type {
  EvaluationResponsesPage,
  ExperimentResponse,
  ExperimentResponsesPage,
} from '@nemo/sdk/generated/platform/schema';
import { queryClient } from '@studio/api/queryClient';
import { ExperimentEditModal } from '@studio/components/ExperimentEditModal';
import { mockApiUrl } from '@studio/mocks/mockApiUrl';
import { server } from '@studio/mocks/node';
import { render, screen, waitFor } from '@studio/tests/util/render';
import { QueryClientProvider } from '@tanstack/react-query';
import userEvent from '@testing-library/user-event';
import { http, HttpResponse } from 'msw';
import { useState } from 'react';

const ORIGINAL: ExperimentResponse = {
  id: 'optimistic-experiment-id',
  name: 'optimistic-experiment',
  workspace: DEFAULT_WORKSPACE,
  description: 'Previous description',
  default_sort: '-created_at',
  is_favorite: false,
  show_evaluations_over_time: false,
};
const EDITED: ExperimentResponse = {
  ...ORIGINAL,
  description: 'Edited description',
  show_evaluations_over_time: true,
};
const AUTHORITATIVE: ExperimentResponse = {
  ...ORIGINAL,
  description: 'Authoritative description',
};
const EMPTY_EVALUATIONS: EvaluationResponsesPage = { data: [] };
const ERROR_DETAIL = 'Experiment settings were rejected';
const EXPERIMENT_URL = mockApiUrl(getGetExperimentQueryKey, DEFAULT_WORKSPACE, ORIGINAL.name);

const displaySettings = (experiment: ExperimentResponse) =>
  `${experiment.description} — evaluations over time: ${experiment.show_evaluations_over_time ? 'on' : 'off'}`;

function ExperimentViews() {
  const [editOpen, setEditOpen] = useState(true);
  const { data: page } = useListExperiments(DEFAULT_WORKSPACE, {
    page: 1,
    page_size: 20,
    filter: { is_favorite: false },
  });
  const { data: detail } = useGetExperiment(DEFAULT_WORKSPACE, ORIGINAL.name);
  const row = page?.data.find((experiment) => experiment.name === ORIGINAL.name);

  return (
    <>
      {row && <p>List: {displaySettings(row)}</p>}
      {detail && (
        <>
          <p>Detail: {displaySettings(detail)}</p>
          <ExperimentEditModal
            open={editOpen}
            onClose={() => setEditOpen(false)}
            workspace={DEFAULT_WORKSPACE}
            group={detail}
          />
        </>
      )}
    </>
  );
}

describe('ExperimentEditModal optimistic settings', () => {
  it.each([
    { outcome: 'reconciles to the server response on success', succeeds: true },
    { outcome: 'restores the previous settings and shows one detail toast', succeeds: false },
  ])('$outcome after showing the edit in both views while saving', async ({ succeeds }) => {
    let saved = ORIGINAL;
    let releasePut!: () => void;
    const putGate = new Promise<void>((resolve) => {
      releasePut = resolve;
    });
    const putStarted = vi.fn();
    server.use(
      http.get(mockApiUrl(getListEvaluationsQueryKey, DEFAULT_WORKSPACE), () =>
        HttpResponse.json(EMPTY_EVALUATIONS)
      ),
      http.get(mockApiUrl(getListExperimentsQueryKey, DEFAULT_WORKSPACE), () =>
        HttpResponse.json<ExperimentResponsesPage>({ data: [saved] })
      ),
      http.get(EXPERIMENT_URL, () => HttpResponse.json(saved)),
      http.put(EXPERIMENT_URL, async () => {
        putStarted();
        await putGate;
        if (!succeeds) {
          return HttpResponse.json({ detail: ERROR_DETAIL }, { status: 422 });
        }
        saved = AUTHORITATIVE;
        return HttpResponse.json(saved);
      })
    );

    const { unmount } = render(
      <QueryClientProvider client={queryClient}>
        <ExperimentViews />
      </QueryClientProvider>
    );
    try {
      const listView = await screen.findByText(`List: ${displaySettings(ORIGINAL)}`);
      const detailView = await screen.findByText(`Detail: ${displaySettings(ORIGINAL)}`);
      const expectViews = (experiment: ExperimentResponse) => {
        expect([listView.textContent, detailView.textContent]).toEqual([
          `List: ${displaySettings(experiment)}`,
          `Detail: ${displaySettings(experiment)}`,
        ]);
      };

      const user = userEvent.setup();
      const description = screen.getByRole('textbox', { name: 'Description (Optional)' });
      await user.clear(description);
      await user.type(description, 'Edited description');
      await user.click(screen.getByRole('switch', { name: 'Evaluate over time' }));
      await user.click(screen.getByRole('button', { name: 'Save' }));

      await waitFor(() => expect(putStarted).toHaveBeenCalledOnce());
      await waitFor(() => expectViews(EDITED));
      releasePut();

      if (!succeeds) {
        expect(await screen.findByTestId('mock-toast-error')).toHaveTextContent(
          `Failed to update experiment: ${ERROR_DETAIL}`
        );
      }
      await waitFor(() => expectViews(succeeds ? AUTHORITATIVE : ORIGINAL));
    } finally {
      releasePut();
      unmount();
      queryClient.clear();
    }
  });
});
