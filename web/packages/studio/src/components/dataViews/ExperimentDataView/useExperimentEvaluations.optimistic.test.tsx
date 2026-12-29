// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { DEFAULT_WORKSPACE } from '@nemo/common/src/models/constants';
import { getListEvaluationsQueryKey } from '@nemo/sdk/generated/platform/evaluations';
import type { EvaluationResponsesPage } from '@nemo/sdk/generated/platform/schema';
import { useExperimentEvaluations } from '@studio/components/dataViews/ExperimentDataView/useExperimentEvaluations';
import { mockEvaluationsPage, mockExperiment } from '@studio/mocks/intake/experiments';
import { mockApiUrl } from '@studio/mocks/mockApiUrl';
import { server } from '@studio/mocks/node';
import { TestProviders } from '@studio/tests/util/TestProviders';
import { act, renderHook, screen, waitFor } from '@testing-library/react';
import { http, HttpResponse } from 'msw';

const {
  data: [target, first],
} = mockEvaluationsPage();
const last = { ...first, id: 'eval_last', name: 'last' };
const pinned = {
  ...first,
  id: 'eval_pinned',
  name: 'already-pinned',
  pinned_at: '2026-01-01T00:00:00Z',
};
const experimentId = mockExperiment('my-group').id;
const listUrl = mockApiUrl(getListEvaluationsQueryKey, DEFAULT_WORKSPACE);
const pinUrl = `${listUrl}/${target.name}/pin`;

function holdResponse() {
  let release!: () => void;
  const gate = new Promise<void>((resolve) => {
    release = resolve;
  });
  return { gate, release, started: vi.fn() };
}

function renderEvaluations() {
  return renderHook(
    () =>
      useExperimentEvaluations({
        workspace: DEFAULT_WORKSPACE,
        experimentId,
        filter: undefined,
        search: '',
        page: 1,
        pageSize: 20,
      }),
    { wrapper: TestProviders }
  );
}

function mockLists(read: (isPinned: boolean) => EvaluationResponsesPage) {
  server.use(
    http.get(listUrl, ({ request }) => {
      const isPinned = new URL(request.url).searchParams.get('filter[is_pinned]') === 'true';
      return HttpResponse.json(read(isPinned));
    })
  );
}

describe('useExperimentEvaluations optimistic pinning', () => {
  it.each(['pin', 'unpin'] as const)(
    'moves a row once while %s is pending and then adopts the refetched row',
    async (action) => {
      const initiallyPinned = action === 'unpin';
      const before = initiallyPinned ? { ...target, pinned_at: pinned.pinned_at } : target;
      const saved = { ...target, pinned_at: initiallyPinned ? null : '2026-01-02T00:00:00Z' };
      const authoritative = { ...saved, dataset_name: 'server-dataset' };
      let committed = false;
      const mutation = holdResponse();
      mockLists((isPinned) => {
        const current = committed ? authoritative : before;
        return {
          data: isPinned
            ? current.pinned_at != null
              ? [current, pinned]
              : [pinned]
            : current.pinned_at != null
              ? [first, last]
              : [first, current, last],
        };
      });
      const mutate = initiallyPinned ? http.delete : http.post;
      server.use(
        mutate(pinUrl, async () => {
          mutation.started();
          await mutation.gate;
          committed = true;
          return HttpResponse.json(saved);
        })
      );

      const { result, unmount } = renderEvaluations();
      const rowNames = () => result.current.rows.map(({ name }) => name);
      try {
        await waitFor(() =>
          expect(rowNames()).toEqual(
            initiallyPinned
              ? [target.name, pinned.name, first.name, last.name]
              : [pinned.name, first.name, target.name, last.name]
          )
        );

        const row = result.current.rows.find(({ name }) => name === target.name)!;
        act(() => result.current.togglePin(row));
        await waitFor(() => expect(mutation.started).toHaveBeenCalledOnce());

        if (initiallyPinned) {
          expect(rowNames()[0]).toBe(pinned.name);
          expect(rowNames().slice(1).sort()).toEqual([first.name, last.name, target.name].sort());
        } else {
          expect(rowNames()).toEqual([target.name, pinned.name, first.name, last.name]);
        }
        expect(
          result.current.rows.some(
            ({ name, pinned_at }) => name === target.name && pinned_at != null
          )
        ).toBe(!initiallyPinned);

        mutation.release();
        await waitFor(() => {
          expect(result.current.rows.find(({ name }) => name === target.name)).toMatchObject(
            authoritative
          );
          expect(rowNames()).toEqual(
            initiallyPinned
              ? [pinned.name, first.name, target.name, last.name]
              : [target.name, pinned.name, first.name, last.name]
          );
        });
      } finally {
        unmount();
        mutation.release();
      }
    }
  );

  it('restores a rejected pin to its original position and shows an error', async () => {
    const mutation = holdResponse();
    mockLists((isPinned) => ({ data: isPinned ? [pinned] : [first, target, last] }));
    server.use(
      http.post(pinUrl, async () => {
        mutation.started();
        await mutation.gate;
        return HttpResponse.json({ detail: 'Pin rejected' }, { status: 422 });
      })
    );

    const { result, unmount } = renderEvaluations();
    const rowNames = () => result.current.rows.map(({ name }) => name);
    const originalOrder = [pinned.name, first.name, target.name, last.name];
    try {
      await waitFor(() => expect(rowNames()).toEqual(originalOrder));

      act(() => result.current.togglePin(result.current.rows[2]));
      await waitFor(() => expect(mutation.started).toHaveBeenCalledOnce());
      expect(rowNames()).toEqual([target.name, pinned.name, first.name, last.name]);
      mutation.release();

      expect(await screen.findByTestId('mock-toast-error')).toHaveTextContent(
        'Failed to pin evaluation.'
      );
      await waitFor(() => {
        expect(rowNames()).toEqual(originalOrder);
        expect(result.current.rows[2].pinned_at == null).toBe(true);
      });
    } finally {
      unmount();
      mutation.release();
    }
  });
});
