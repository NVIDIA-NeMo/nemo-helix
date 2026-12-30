// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { DEFAULT_WORKSPACE } from '@nemo/common/src/models/constants';
import {
  getGetEvaluationQueryKey,
  getListEvaluationsQueryKey,
} from '@nemo/sdk/generated/platform/evaluations';
import { getListExperimentsQueryKey } from '@nemo/sdk/generated/platform/experiments';
import type { EvaluationResponsesPage } from '@nemo/sdk/generated/platform/schema';
import { AddToGroupModal } from '@studio/components/dataViews/ExperimentDataView/AddToGroupModal';
import { useExperimentEvaluations } from '@studio/components/dataViews/ExperimentDataView/useExperimentEvaluations';
import { holdResponse } from '@studio/mocks/holdResponse';
import { mockEvaluationsPage, mockExperiment } from '@studio/mocks/intake/experiments';
import { mockApiUrl } from '@studio/mocks/mockApiUrl';
import { server } from '@studio/mocks/node';
import { TestProviders } from '@studio/tests/util/TestProviders';
import { QueryClient, QueryClientProvider, useQueryClient } from '@tanstack/react-query';
import { act, renderHook, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { http, HttpResponse } from 'msw';
import { type PropsWithChildren, useState } from 'react';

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

function mockDetail(row: typeof target) {
  server.use(
    http.get(mockApiUrl(getGetEvaluationQueryKey, DEFAULT_WORKSPACE, row.name), () =>
      HttpResponse.json(row)
    )
  );
}

function useEvaluationPage(group: string, page = 1, onEmptyLastPage?: () => void) {
  return useExperimentEvaluations({
    workspace: DEFAULT_WORKSPACE,
    experimentId: group,
    filter: undefined,
    search: '',
    page,
    pageSize: 20,
    onEmptyLastPage,
  });
}

function renderEvaluations() {
  return renderHook(({ page }) => useEvaluationPage(experimentId, page), {
    wrapper: TestProviders,
    initialProps: { page: 1 },
  });
}

function mockLists(
  read: (
    isPinned: boolean,
    page: number,
    group: string | null
  ) => EvaluationResponsesPage | Promise<EvaluationResponsesPage>
) {
  server.use(
    http.get(listUrl, async ({ request }) => {
      const { searchParams } = new URL(request.url);
      const isPinned = searchParams.get('filter[is_pinned]') === 'true';
      return HttpResponse.json(
        await read(
          isPinned,
          Number(searchParams.get('page')),
          searchParams.get('filter[experiment_id]')
        )
      );
    })
  );
}

describe('useExperimentEvaluations optimistic pinning', () => {
  it.each(['pin', 'unpin'] as const)(
    'keeps a row visible through %s and staggered refetches, then adopts the refetched row',
    async (action) => {
      const initiallyPinned = action === 'unpin';
      const before = initiallyPinned ? { ...target, pinned_at: pinned.pinned_at } : target;
      const saved = { ...target, pinned_at: initiallyPinned ? null : '2026-01-02T00:00:00Z' };
      const authoritative = { ...saved, dataset_name: 'server-dataset' };
      let committed = false;
      const mutation = holdResponse();
      const destination = holdResponse();
      const sourceNeighbor = initiallyPinned ? pinned : first;
      const refreshedNeighbor = { ...sourceNeighbor, dataset_name: 'refreshed-source' };
      mockLists(async (isPinned) => {
        if (committed && isPinned !== initiallyPinned) {
          destination.started();
          await destination.gate;
        }
        const current = committed ? authoritative : before;
        const otherPinned = committed && initiallyPinned ? refreshedNeighbor : pinned;
        const otherUnpinned = committed && !initiallyPinned ? refreshedNeighbor : first;
        if (isPinned) {
          return { data: current.pinned_at != null ? [current, otherPinned] : [otherPinned] };
        }
        return {
          data: current.pinned_at != null ? [otherUnpinned, last] : [otherUnpinned, current, last],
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

        const row = result.current.rows.find(({ name }) => name === target.name);
        if (!row) {
          throw new Error(`Missing evaluation ${target.name}`);
        }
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
        await waitFor(() => expect(destination.started).toHaveBeenCalled());
        await waitFor(() =>
          expect(
            result.current.rows.find(({ name }) => name === sourceNeighbor.name)
          ).toMatchObject(refreshedNeighbor)
        );
        expect(rowNames().filter((name) => name === target.name)).toEqual([target.name]);

        destination.release();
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
        destination.release();
      }
    }
  );

  it('keeps a newer server-pinned row above a pending pin', async () => {
    const newer = {
      ...pinned,
      id: 'eval_newer',
      name: 'newer-pin',
      pinned_at: '2026-03-01T00:00:00Z',
    };
    const mutation = holdResponse();
    mockLists((isPinned) => ({ data: isPinned ? [newer, pinned] : [first, target] }));
    server.use(
      http.post(pinUrl, async () => {
        mutation.started();
        await mutation.gate;
        return HttpResponse.json({ ...target, pinned_at: '2026-02-01T00:00:00Z' });
      })
    );

    const { result, unmount } = renderEvaluations();
    const rowNames = () => result.current.rows.map(({ name }) => name);
    try {
      await waitFor(() =>
        expect(rowNames()).toEqual([newer.name, pinned.name, first.name, target.name])
      );

      vi.setSystemTime(new Date('2026-02-01T00:00:00Z'));
      act(() => result.current.togglePin(result.current.rows[3]));
      await waitFor(() => expect(mutation.started).toHaveBeenCalledOnce());

      expect(rowNames()).toEqual([newer.name, target.name, pinned.name, first.name]);
    } finally {
      unmount();
      mutation.release();
      vi.useRealTimers();
    }
  });

  it('does not add a pending unpin to a different page', async () => {
    const before = { ...target, pinned_at: pinned.pinned_at };
    const mutation = holdResponse();
    mockLists((isPinned, page) => ({
      data: isPinned ? [before, pinned] : page === 1 ? [first] : [last],
    }));
    server.use(
      http.delete(pinUrl, async () => {
        mutation.started();
        await mutation.gate;
        return HttpResponse.json({ ...target, pinned_at: null });
      })
    );

    const { result, rerender, unmount } = renderEvaluations();
    const rowNames = () => result.current.rows.map(({ name }) => name);
    try {
      await waitFor(() => expect(rowNames()).toEqual([target.name, pinned.name, first.name]));

      act(() => result.current.togglePin(result.current.rows[0]));
      await waitFor(() => expect(mutation.started).toHaveBeenCalledOnce());
      expect(rowNames()[0]).toBe(pinned.name);

      rerender({ page: 2 });
      expect(rowNames()).not.toContain(target.name);
      await waitFor(() => expect(rowNames()).toContain(last.name));
      expect(rowNames()).toEqual([pinned.name, last.name]);
    } finally {
      unmount();
      mutation.release();
    }
  });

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

describe('evaluation membership edits', () => {
  const other = mockExperiment('other-group');
  const destination = mockExperiment('destination');
  const member = {
    ...target,
    id: 'shared-evaluation',
    experiment_ids: [experimentId, other.id],
  };

  function renderMembershipEditors(removeFirst = false) {
    const detail = holdResponse();
    const patch = holdResponse();
    let saved = member;
    mockLists((isPinned, _page, group) => ({
      data: !isPinned && group && saved.experiment_ids.includes(group) ? [saved] : [],
    }));
    server.use(
      http.get(mockApiUrl(getListExperimentsQueryKey, DEFAULT_WORKSPACE), () =>
        HttpResponse.json({ data: [destination] })
      ),
      http.get(mockApiUrl(getGetEvaluationQueryKey, DEFAULT_WORKSPACE, member.name), async () => {
        detail.started();
        if (!removeFirst) {
          await detail.gate;
        }
        return HttpResponse.json(saved);
      }),
      http.patch<never, { experiment_ids: string[] }>(
        `${listUrl}/${member.name}`,
        async ({ request }) => {
          const body = await request.json();
          patch.started(body);
          await patch.gate;
          saved = { ...saved, experiment_ids: body.experiment_ids };
          return HttpResponse.json(saved);
        }
      )
    );

    function wrapper({ children }: PropsWithChildren) {
      return (
        <TestProviders>
          {children}
          <AddToGroupModal
            open
            onClose={vi.fn()}
            workspace={DEFAULT_WORKSPACE}
            evaluations={[member]}
          />
        </TestProviders>
      );
    }

    const { result, unmount } = renderHook(
      () => ({ ...useEvaluationPage(experimentId), client: useQueryClient() }),
      { wrapper }
    );
    return {
      result,
      detail,
      patch,
      dispose() {
        unmount();
        detail.release();
        patch.release();
      },
    };
  }

  async function selectDestination() {
    const user = userEvent.setup();
    await user.click(screen.getByRole('combobox', { name: /experiment/i }));
    await user.click(await screen.findByRole('option', { name: destination.name }));
    return user;
  }

  it('queues Add behind Remove and reads the updated memberships when it runs', async () => {
    const { result, detail, patch, dispose } = renderMembershipEditors(true);
    try {
      const user = await selectDestination();
      await waitFor(() => expect(result.current.rows).toMatchObject([member]));
      act(() => result.current.removeFromGroup(result.current.rows[0]));
      await waitFor(() =>
        expect(patch.started).toHaveBeenCalledExactlyOnceWith({ experiment_ids: [other.id] })
      );

      await user.click(screen.getByRole('button', { name: 'Add' }));

      expect(screen.getByRole('button', { name: 'Adding…' })).toBeDisabled();
      expect(detail.started).toHaveBeenCalledOnce();
      expect(patch.started).toHaveBeenCalledOnce();

      patch.release();
      await waitFor(() =>
        expect(patch.started).toHaveBeenNthCalledWith(2, {
          experiment_ids: [other.id, destination.id],
        })
      );
      expect(detail.started).toHaveBeenCalledTimes(2);
      await waitFor(() => expect(result.current.client.isMutating()).toBe(0));
    } finally {
      dispose();
    }
  });

  it('hides a queued Remove while Add is reading and writing, then preserves the added membership', async () => {
    const { result, detail, patch, dispose } = renderMembershipEditors();
    try {
      const user = await selectDestination();
      await waitFor(() => expect(result.current.rows).toMatchObject([member]));
      await user.click(screen.getByRole('button', { name: 'Add' }));
      await waitFor(() => expect(detail.started).toHaveBeenCalledOnce());

      await act(async () => result.current.removeFromGroup(result.current.rows[0]));
      await waitFor(() => expect(result.current.rows).toEqual([]));
      expect(patch.started).not.toHaveBeenCalled();
      expect(detail.started).toHaveBeenCalledOnce();

      detail.release();
      await waitFor(() =>
        expect(patch.started).toHaveBeenCalledExactlyOnceWith({
          experiment_ids: [experimentId, other.id, destination.id],
        })
      );
      expect(detail.started).toHaveBeenCalledOnce();

      patch.release();
      await waitFor(() =>
        expect(patch.started).toHaveBeenNthCalledWith(2, {
          experiment_ids: [other.id, destination.id],
        })
      );
      expect(detail.started).toHaveBeenCalledTimes(2);
      await waitFor(() => expect(result.current.client.isMutating()).toBe(0));
    } finally {
      dispose();
    }
  });
});

describe('useExperimentEvaluations optimistic removal', () => {
  it.each([
    { outcome: 'adopts the authoritative list on success', succeeds: true },
    { outcome: 'restores the original row and shows one error on rejection', succeeds: false },
  ])('hides the row only in the source group and $outcome', async ({ succeeds }) => {
    const otherGroup = mockExperiment('other-group').id;
    const member = {
      ...target,
      experiment_ids: [experimentId, otherGroup],
      pinned_at: succeeds ? '2026-02-01T00:00:00Z' : null,
    };
    const original = succeeds ? [member, pinned, first, last] : [pinned, first, member, last];
    const remainingNames = [pinned.name, first.name, last.name];
    const updatedFirst = { ...first, dataset_name: 'refetched-dataset' };
    const saved = { ...member, experiment_ids: [otherGroup] };
    const mutation = holdResponse();
    mockDetail(member);
    let committed = false;
    mockLists((isPinned, _page, group) => {
      const rows =
        group === otherGroup
          ? [committed ? saved : member]
          : committed
            ? [pinned, updatedFirst, last]
            : original;
      return { data: rows.filter((row) => (row.pinned_at != null) === isPinned) };
    });
    server.use(
      http.patch(`${listUrl}/${member.name}`, async ({ request }) => {
        mutation.started(await request.json());
        await mutation.gate;
        if (!succeeds) {
          return HttpResponse.json({ detail: 'Removal rejected' }, { status: 422 });
        }
        committed = true;
        return HttpResponse.json(saved);
      })
    );

    const { result, unmount } = renderHook(
      () => ({
        source: useEvaluationPage(experimentId),
        other: useEvaluationPage(otherGroup),
      }),
      { wrapper: TestProviders }
    );
    const sourceNames = () => result.current.source.rows.map(({ name }) => name);
    try {
      await waitFor(() => {
        expect(sourceNames()).toEqual(original.map(({ name }) => name));
        expect(result.current.other.rows).toMatchObject([member]);
      });

      const row = result.current.source.rows.find(({ name }) => name === member.name);
      if (!row) {
        throw new Error(`Missing evaluation ${member.name}`);
      }
      act(() => result.current.source.removeFromGroup(row));
      await waitFor(() =>
        expect(mutation.started).toHaveBeenCalledExactlyOnceWith({ experiment_ids: [otherGroup] })
      );
      expect(sourceNames()).toEqual(remainingNames);
      expect(result.current.other.rows).toMatchObject([member]);

      mutation.release();
      if (succeeds) {
        await waitFor(() => {
          expect(result.current.source.rows[1]).toMatchObject(updatedFirst);
          expect(sourceNames()).toEqual(remainingNames);
          expect(result.current.other.rows).toMatchObject([saved]);
        });
        await act(async () => result.current.other.removeFromGroup(result.current.other.rows[0]));
        expect(result.current.other.rows).toMatchObject([saved]);
        expect(mutation.started).toHaveBeenCalledOnce();
      } else {
        expect((await screen.findByTestId('mock-toast-error')).textContent).toBe(
          'Failed to remove the evaluation from this experiment. Removal rejected'
        );
        await waitFor(() => expect(result.current.source.rows).toMatchObject(original));
        expect(screen.getAllByTestId('mock-toast-error')).toHaveLength(1);
      }
      expect(result.current.other.rows.map(({ name }) => name)).toEqual([member.name]);
    } finally {
      unmount();
      mutation.release();
    }
  });

  function holdSharedRemoval() {
    const otherGroup = mockExperiment('other-group').id;
    const member = { ...target, experiment_ids: [experimentId, otherGroup] };
    const mutation = holdResponse();
    mockDetail(member);
    mockLists((isPinned) => ({ data: isPinned ? [] : [member] }));
    server.use(
      http.patch(`${listUrl}/${target.name}`, async ({ request }) => {
        mutation.started(await request.json());
        await mutation.gate;
        return HttpResponse.json({ detail: 'Removal rejected' }, { status: 422 });
      })
    );
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    function wrapper({ children }: PropsWithChildren) {
      return (
        <TestProviders>
          <QueryClientProvider client={client}>{children}</QueryClientProvider>
        </TestProviders>
      );
    }
    const renderGroup = (group: string) => renderHook(() => useEvaluationPage(group), { wrapper });
    return { otherGroup, member, mutation, renderGroup, client };
  }

  it('queues a second removal from another group while the first is pending', async () => {
    const { otherGroup, member, mutation, renderGroup, client } = holdSharedRemoval();
    const { result: source, unmount: unmountSource } = renderGroup(experimentId);
    const { result: other, unmount: unmountOther } = renderGroup(otherGroup);
    try {
      await waitFor(() => {
        expect(source.current.rows).toMatchObject([member]);
        expect(other.current.rows).toMatchObject([member]);
      });
      act(() => source.current.removeFromGroup(source.current.rows[0]));
      await waitFor(() => expect(mutation.started).toHaveBeenCalledOnce());

      await act(async () => other.current.removeFromGroup(other.current.rows[0]));
      await waitFor(() => expect(other.current.rows).toEqual([]));
      expect(mutation.started).toHaveBeenCalledOnce();

      mutation.release();
      await waitFor(() =>
        expect(mutation.started).toHaveBeenNthCalledWith(2, { experiment_ids: [experimentId] })
      );
      await waitFor(() => expect(other.current.rows).toMatchObject([member]));
    } finally {
      unmountSource();
      unmountOther();
      mutation.release();
      client.clear();
    }
  });

  it('keeps the row hidden when its group remounts during removal', async () => {
    const { member, mutation, renderGroup, client } = holdSharedRemoval();
    const { result: source, unmount: unmountSource } = renderGroup(experimentId);
    try {
      await waitFor(() => expect(source.current.rows).toMatchObject([member]));
      act(() => source.current.removeFromGroup(source.current.rows[0]));
      await waitFor(() => expect(mutation.started).toHaveBeenCalledOnce());
      expect(source.current.rows).toEqual([]);

      unmountSource();
      const { result: remounted, unmount } = renderGroup(experimentId);
      try {
        await waitFor(() => expect(remounted.current.isFetching).toBe(false));
        expect(remounted.current.rows).toEqual([]);
      } finally {
        unmount();
      }
    } finally {
      unmountSource();
      mutation.release();
      client.clear();
    }
  });

  it('preserves a newer membership already fetched by another group when removal settles', async () => {
    const otherGroup = mockExperiment('other-group').id;
    const newGroup = mockExperiment('new-group').id;
    const member = { ...target, experiment_ids: [experimentId, otherGroup] };
    const newer = { ...member, experiment_ids: [otherGroup, newGroup] };
    const updatedFirst = { ...first, dataset_name: 'refetched-after-removal' };
    const mutation = holdResponse();
    mockDetail(member);
    const reconciliation = holdResponse();
    let committed = false;
    let otherRow = member;
    mockLists(async (isPinned, _page, group) => {
      if (group === otherGroup) {
        if (committed && !isPinned) {
          await reconciliation.gate;
        }
        return { data: isPinned ? [] : [otherRow] };
      }
      return { data: isPinned ? [] : committed ? [updatedFirst] : [first, member] };
    });
    server.use(
      http.patch(`${listUrl}/${member.name}`, async () => {
        mutation.started();
        await mutation.gate;
        committed = true;
        return HttpResponse.json({ ...member, experiment_ids: [otherGroup] });
      })
    );
    const { result, unmount } = renderHook(
      () => ({
        source: useEvaluationPage(experimentId),
        other: useEvaluationPage(otherGroup),
        client: useQueryClient(),
      }),
      { wrapper: TestProviders }
    );
    try {
      await waitFor(() => {
        expect(result.current.source.rows).toMatchObject([first, member]);
        expect(result.current.other.rows).toMatchObject([member]);
      });
      act(() => result.current.source.removeFromGroup(result.current.source.rows[1]));
      await waitFor(() => expect(mutation.started).toHaveBeenCalledOnce());

      otherRow = newer;
      await act(async () => {
        await result.current.client.refetchQueries({
          queryKey: getListEvaluationsQueryKey(DEFAULT_WORKSPACE, {
            filter: { experiment_id: otherGroup },
          }),
        });
      });
      await waitFor(() => expect(result.current.other.rows).toMatchObject([newer]));

      mutation.release();
      await waitFor(() => expect(result.current.source.rows).toMatchObject([updatedFirst]));
      expect(result.current.other.rows).toMatchObject([newer]);
    } finally {
      unmount();
      mutation.release();
      reconciliation.release();
    }
  });

  it('keeps a confirmed removal hidden after a stale list refetch settles', async () => {
    const otherGroup = mockExperiment('other-group').id;
    const member = { ...target, experiment_ids: [experimentId, otherGroup] };
    const refetched = { ...first, dataset_name: 'reconciled-dataset' };
    const reconciliation = holdResponse();
    let committed = false;
    mockDetail(member);
    mockLists(async (isPinned) => {
      if (isPinned) {
        return { data: [] };
      }
      if (committed) {
        reconciliation.started();
        await reconciliation.gate;
      }
      return { data: [member, committed ? refetched : first] };
    });
    server.use(
      http.patch(`${listUrl}/${member.name}`, () => {
        committed = true;
        return HttpResponse.json({ ...member, experiment_ids: [otherGroup] });
      })
    );

    const { result, unmount } = renderHook(
      () => ({ page: useEvaluationPage(experimentId), client: useQueryClient() }),
      { wrapper: TestProviders }
    );
    try {
      await waitFor(() => expect(result.current.page.rows).toMatchObject([member, first]));
      act(() => result.current.page.removeFromGroup(result.current.page.rows[0]));
      await waitFor(() => expect(reconciliation.started).toHaveBeenCalledOnce());
      expect(result.current.page.rows).toMatchObject([first]);

      reconciliation.release();
      await waitFor(() => {
        expect(result.current.client.isMutating()).toBe(0);
        expect(result.current.page.rows).toMatchObject([refetched]);
      });
    } finally {
      unmount();
      reconciliation.release();
    }
  });

  it.each([false, true])(
    'steps back when queued removals empty the settled last unpinned page (pinned rows: %s)',
    async (showPinned) => {
      const otherGroup = mockExperiment('other-group').id;
      const members = [target, last].map((row) => ({
        ...row,
        experiment_ids: [experimentId, otherGroup],
      }));
      const rejection = holdResponse();
      const previousPage = holdResponse();
      mockLists(async (isPinned, page) => {
        if (isPinned) {
          return { data: showPinned ? [pinned] : [] };
        }
        if (page === 1) {
          previousPage.started();
          await previousPage.gate;
        }
        const data = page === 1 ? [first] : members;
        return {
          data,
          pagination: {
            page,
            page_size: 20,
            current_page_size: data.length,
            total_pages: 2,
            total_results: 22,
          },
        };
      });
      for (const row of members) {
        mockDetail(row);
        server.use(
          http.patch(`${listUrl}/${row.name}`, async () => {
            rejection.started();
            await rejection.gate;
            return HttpResponse.json({ detail: 'Removal rejected' }, { status: 422 });
          })
        );
      }

      const { result, unmount } = renderHook(
        () => {
          const [page, setPage] = useState(2);
          const evaluations = useEvaluationPage(experimentId, page, () =>
            setPage((current) => current - 1)
          );
          return { page, evaluations, client: useQueryClient() };
        },
        { wrapper: TestProviders }
      );
      try {
        await waitFor(() =>
          expect(result.current.evaluations.rows.slice(-2)).toMatchObject(members)
        );
        const [one, two] = result.current.evaluations.rows.slice(-2);
        act(() => result.current.evaluations.removeFromGroup(one));
        await waitFor(() => expect(rejection.started).toHaveBeenCalledOnce());
        expect(result.current.page).toBe(2);

        act(() => result.current.evaluations.removeFromGroup(two));
        expect(result.current.page).toBe(1);
        await waitFor(() => {
          expect(result.current.evaluations.rows).toMatchObject(showPinned ? [pinned] : []);
          expect(result.current.evaluations.isLoading).toBe(!showPinned);
        });

        previousPage.release();
        rejection.release();
        await waitFor(() => {
          expect(rejection.started).toHaveBeenCalledTimes(2);
          expect(result.current.client.isMutating()).toBe(0);
          expect(result.current.evaluations.rows).toMatchObject(
            showPinned ? [pinned, first] : [first]
          );
        });
        expect(result.current.page).toBe(1);
      } finally {
        unmount();
        previousPage.release();
        rejection.release();
      }
    }
  );

  it('preserves a server membership added after the source row was fetched', async () => {
    const otherGroup = mockExperiment('other-group').id;
    const newGroup = mockExperiment('new-group').id;
    const stale = { ...target, experiment_ids: [experimentId, otherGroup] };
    mockDetail({ ...stale, experiment_ids: [experimentId, otherGroup, newGroup] });
    mockLists((isPinned) => ({ data: isPinned ? [] : [stale] }));
    const patch = holdResponse();
    server.use(
      http.patch(`${listUrl}/${stale.name}`, async ({ request }) => {
        patch.started(await request.json());
        await patch.gate;
        return HttpResponse.json({ ...stale, experiment_ids: [otherGroup, newGroup] });
      })
    );

    const { result, unmount } = renderEvaluations();
    try {
      await waitFor(() => expect(result.current.rows).toMatchObject([stale]));
      act(() => result.current.removeFromGroup(result.current.rows[0]));
      await waitFor(() => expect(patch.started).toHaveBeenCalledOnce());
      expect(patch.started).toHaveBeenCalledWith({ experiment_ids: [otherGroup, newGroup] });
    } finally {
      unmount();
      patch.release();
    }
  });

  it('does not remove an evaluation from its only group', async () => {
    const patch = vi.fn(() => HttpResponse.json(target));
    mockLists((isPinned) => ({ data: isPinned ? [] : [target] }));
    server.use(http.patch(`${listUrl}/${target.name}`, patch));

    const { result } = renderEvaluations();
    await waitFor(() => expect(result.current.rows).toMatchObject([target]));

    await act(async () => result.current.removeFromGroup(result.current.rows[0]));

    expect(result.current.rows).toMatchObject([target]);
    expect(patch).not.toHaveBeenCalled();
  });
});
