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
  ExperimentUpdateRequest,
} from '@nemo/sdk/generated/platform/schema';
import { queryClient } from '@studio/api/queryClient';
import { ExperimentEditModal } from '@studio/components/ExperimentEditModal';
import { mockApiUrl } from '@studio/mocks/mockApiUrl';
import { server } from '@studio/mocks/node';
import { TestProviders } from '@studio/tests/util/TestProviders';
import { QueryClientProvider } from '@tanstack/react-query';
import { render, screen, waitFor } from '@testing-library/react';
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
  `${experiment.description ?? ''} — evaluations over time: ${experiment.show_evaluations_over_time ? 'on' : 'off'}`;

function mockExperimentReads(read: () => ExperimentResponse) {
  const readDetail = vi.fn(() => HttpResponse.json(read()));
  server.use(
    http.get(mockApiUrl(getListEvaluationsQueryKey, DEFAULT_WORKSPACE), () =>
      HttpResponse.json(EMPTY_EVALUATIONS)
    ),
    http.get(mockApiUrl(getListExperimentsQueryKey, DEFAULT_WORKSPACE), () =>
      HttpResponse.json<ExperimentResponsesPage>({ data: [read()] })
    ),
    http.get(EXPERIMENT_URL, readDetail)
  );
  return readDetail;
}

function ExperimentViews({ editorKey }: { editorKey: number }) {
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
            key={editorKey}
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

const experimentViews = (editorKey = 0) => (
  <QueryClientProvider client={queryClient}>
    <ExperimentViews editorKey={editorKey} />
  </QueryClientProvider>
);

function holdPut() {
  let release!: () => void;
  const gate = new Promise<void>((resolve) => {
    release = resolve;
  });
  return { gate, release, started: vi.fn() };
}

describe('ExperimentEditModal optimistic settings', () => {
  it.each([
    { outcome: 'reconciles to the server response on success', succeeds: true },
    { outcome: 'restores the previous settings and shows one detail toast', succeeds: false },
  ])('$outcome after showing the edit in both views while saving', async ({ succeeds }) => {
    let saved = ORIGINAL;
    mockExperimentReads(() => saved);
    const put = holdPut();
    server.use(
      http.put(EXPERIMENT_URL, async () => {
        put.started();
        await put.gate;
        if (!succeeds) {
          return HttpResponse.json({ detail: ERROR_DETAIL }, { status: 422 });
        }
        saved = AUTHORITATIVE;
        return HttpResponse.json(saved);
      })
    );

    const { unmount } = render(experimentViews(), { wrapper: TestProviders });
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

      await waitFor(() => expect(put.started).toHaveBeenCalledOnce());
      await waitFor(() => expectViews(EDITED));
      put.release();

      if (!succeeds) {
        expect(await screen.findByTestId('mock-toast-error')).toHaveTextContent(
          `Failed to update experiment: ${ERROR_DETAIL}`
        );
      }
      await waitFor(() => expectViews(succeeds ? AUTHORITATIVE : ORIGINAL));
    } finally {
      unmount();
      put.release();
      queryClient.clear();
    }
  });

  it('keeps a cleared description blank in both views after the server reconciles', async () => {
    let saved = ORIGINAL;
    const readDetail = mockExperimentReads(() => saved);
    const put = holdPut();
    server.use(
      http.put(EXPERIMENT_URL, async ({ request }) => {
        const { description } = (await request.json()) as Pick<
          ExperimentUpdateRequest,
          'description'
        >;
        put.started();
        await put.gate;
        if (description !== undefined) {
          saved = { ...saved, description };
        }
        return HttpResponse.json(saved);
      })
    );

    const { unmount } = render(experimentViews(), { wrapper: TestProviders });
    try {
      const user = userEvent.setup();
      await user.clear(await screen.findByRole('textbox', { name: 'Description (Optional)' }));
      await user.click(screen.getByRole('button', { name: 'Save' }));
      await waitFor(() => expect(put.started).toHaveBeenCalledOnce());
      expect(await screen.findByText('List: — evaluations over time: off')).toBeVisible();
      expect(await screen.findByText('Detail: — evaluations over time: off')).toBeVisible();

      readDetail.mockClear();
      put.release();
      await waitFor(() => expect(readDetail).toHaveBeenCalled());
      await waitFor(() => expect(screen.queryByRole('dialog')).not.toBeInTheDocument());
      expect(screen.getByText('List: — evaluations over time: off')).toBeVisible();
      expect(screen.getByText('Detail: — evaluations over time: off')).toBeVisible();
    } finally {
      unmount();
      put.release();
      queryClient.clear();
    }
  });

  it('disables saving in a remounted editor until the previous save settles', async () => {
    mockExperimentReads(() => ORIGINAL);
    const put = holdPut();
    server.use(
      http.put(EXPERIMENT_URL, async () => {
        put.started();
        await put.gate;
        return HttpResponse.json({ detail: ERROR_DETAIL }, { status: 422 });
      })
    );

    const { rerender, unmount } = render(experimentViews(), { wrapper: TestProviders });
    try {
      const user = userEvent.setup();
      await user.click(await screen.findByRole('button', { name: 'Save' }));
      await waitFor(() => expect(put.started).toHaveBeenCalledOnce());

      rerender(experimentViews(1));
      const save = await screen.findByRole('button', { name: /^sav/i });
      expect(save).toBeDisabled();

      put.release();
      await waitFor(() => expect(save).toBeEnabled());
    } finally {
      unmount();
      put.release();
      queryClient.clear();
    }
  });
});
