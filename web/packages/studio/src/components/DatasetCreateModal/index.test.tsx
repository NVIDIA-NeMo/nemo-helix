// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { MockToastProvider } from '@nemo/common/src/tests/MockToastProvider';
import {
  getFilesListFilesetsQueryKey,
  getFilesRetrieveFilesetQueryKey,
  useFilesListFilesets,
  useFilesRetrieveFileset,
} from '@nemo/sdk/generated/platform/files';
import type { FilesetOutput as Dataset } from '@nemo/sdk/generated/platform/schema';
import { DatasetCreateModal } from '@studio/components/DatasetCreateModal';
import { DatasetCreateModalMode } from '@studio/components/DatasetCreateModal/constants';
import { useOwnedFirstFilesets } from '@studio/components/FilesetsTable/useOwnedFirstFilesets';
import { PLATFORM_BASE_URL } from '@studio/constants/environment';
import { ROUTE_PARAMS } from '@studio/constants/routes';
import { dataset as fixture } from '@studio/mocks/datasets';
import { holdResponse } from '@studio/mocks/holdResponse';
import { mockApiUrl } from '@studio/mocks/mockApiUrl';
import { server } from '@studio/mocks/node';
import { mockUseNavigate, mockUseParams } from '@studio/tests/util/mockUseParams';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { act, render, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { http, HttpResponse } from 'msw';
import { useState } from 'react';
import { BrowserRouter } from 'react-router';

vi.mock('@studio/api/datasets/useDatasetCreate', () => ({
  useDatasetCreate: () => ({
    mutateAsync: vi.fn(),
    error: null,
    isPending: false,
    reset: vi.fn(),
  }),
}));

let queryClient: QueryClient;

const ownerId = 'fileset-owner';
const original = {
  ...fixture,
  workspace: 'test-workspace',
  created_by: ownerId,
  description: 'Original fileset description',
};
const edited = 'Edited fileset description';
const authoritative = 'Authoritative fileset description';
const rejected = 'This description is not allowed';
const listUrl = mockApiUrl(getFilesListFilesetsQueryKey, original.workspace);
const detailUrl = mockApiUrl(getFilesRetrieveFilesetQueryKey, original.workspace, original.name);

function FilesetDescriptions() {
  const plain = useFilesListFilesets(original.workspace, { page: 1, page_size: 20 });
  const owned = useOwnedFirstFilesets({
    workspace: original.workspace,
    ownerId,
    page: 1,
    pageSize: 20,
    sort: undefined,
    filter: {},
  });
  const detail = useFilesRetrieveFileset(original.workspace, original.name);
  return (
    <>
      <p>List: {plain.data?.data.find((fileset) => fileset.id === original.id)?.description}</p>
      <p>
        Owned first: {owned.data?.data.find((fileset) => fileset.id === original.id)?.description}
      </p>
      <p>Detail: {detail.data?.description}</p>
    </>
  );
}

function mockDescriptionUpdate(succeeds: boolean) {
  const patch = holdResponse();
  const refetch = holdResponse();
  let stored = original;
  let responded = false;
  server.use(
    http.get(listUrl, async ({ request }) => {
      if (responded) {
        await refetch.gate;
      }
      const params = new URL(request.url).searchParams;
      const isOthersList = params.has('filter');
      const data = isOthersList ? [] : [stored];
      return HttpResponse.json({ data, pagination: { total_results: data.length } });
    }),
    http.get(detailUrl, async () => {
      if (responded) {
        refetch.started();
        await refetch.gate;
      }
      return HttpResponse.json(stored);
    }),
    http.patch(detailUrl, async ({ request }) => {
      patch.started(await request.json());
      await patch.gate;
      responded = true;
      if (!succeeds && patch.started.mock.calls.length === 1) {
        return HttpResponse.json({ detail: rejected }, { status: 422 });
      }
      stored = { ...original, description: authoritative };
      return HttpResponse.json({ ...stored, description: edited });
    })
  );
  return { patch, refetch };
}

describe('DatasetCreateModal', () => {
  beforeEach(() => {
    queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    mockUseParams({
      [ROUTE_PARAMS.workspace]: 'test-workspace',
    });
    mockUseNavigate();
  });
  const Wrapper = ({ children }: { children: React.ReactNode }) => (
    <MockToastProvider>
      <QueryClientProvider client={queryClient}>
        <BrowserRouter>{children}</BrowserRouter>
      </QueryClientProvider>
    </MockToastProvider>
  );

  it('should transform spaces to dashes in dataset name field as user types', async () => {
    const user = userEvent.setup();
    render(
      <Wrapper>
        <DatasetCreateModal open onClose={vi.fn()} />
      </Wrapper>
    );

    const nameInput = screen.getByPlaceholderText('Name this dataset') as HTMLInputElement;

    await user.type(nameInput, 'my dataset name');

    expect(nameInput.value).toBe('my-dataset-name');
  });

  describe('Edit mode', () => {
    it('should not allow name editing in edit mode', async () => {
      render(
        <Wrapper>
          <DatasetCreateModal open onClose={vi.fn()} mode={DatasetCreateModalMode.Edit} />
        </Wrapper>
      );
      const nameInput = screen.getByPlaceholderText('Name this dataset') as HTMLInputElement;
      expect(nameInput).toBeDisabled();
    });

    it('should autofill the form fields in edit mode', async () => {
      const dataset: Dataset = {
        id: 'test-id',
        name: 'test-dataset',
        workspace: 'default',
        description: 'test-description',
        purpose: 'dataset',
        storage: { type: 'local', path: '/data' } as const,
        metadata: {},
        custom_fields: {},
        project: 'default',
        created_at: '2024-01-01T00:00:00Z',
        updated_at: '2024-01-01T00:00:00Z',
      };
      render(
        <Wrapper>
          <DatasetCreateModal
            open
            onClose={vi.fn()}
            mode={DatasetCreateModalMode.Edit}
            dataset={dataset}
          />
        </Wrapper>
      );
      await waitFor(() =>
        expect(screen.getByPlaceholderText('Name this dataset')).toHaveValue(dataset.name)
      );
      await waitFor(() =>
        expect(
          screen.getByPlaceholderText('Provide a useful description for this dataset')
        ).toHaveValue(dataset.description)
      );
    });

    it.each([
      { outcome: 'reconciles to the server description', succeeds: true },
      { outcome: 'restores the previous description and shows one error', succeeds: false },
    ])('optimistically updates all three views and $outcome', async ({ succeeds }) => {
      // Exercise draft recovery even when inactive queries are collected immediately.
      queryClient.setDefaultOptions({ queries: { retry: false, gcTime: 0 } });
      const { patch, refetch } = mockDescriptionUpdate(succeeds);
      function Editor() {
        const [open, setOpen] = useState(true);
        return (
          <>
            <FilesetDescriptions />
            <button type="button" onClick={() => setOpen(true)}>
              Reopen editor
            </button>
            {open && (
              <DatasetCreateModal
                open
                onClose={() => setOpen(false)}
                mode={DatasetCreateModalMode.Edit}
                dataset={original}
              />
            )}
          </>
        );
      }
      const { unmount } = render(
        <Wrapper>
          <Editor />
        </Wrapper>
      );
      const prefixes = ['List', 'Owned first', 'Detail'];
      try {
        const views = await Promise.all(
          prefixes.map((prefix) => screen.findByText(`${prefix}: ${original.description}`))
        );
        const expectDescription = (description: string) => {
          expect(views.map((view) => view.textContent)).toEqual(
            prefixes.map((prefix) => `${prefix}: ${description}`)
          );
        };

        const user = userEvent.setup();
        const input = screen.getByPlaceholderText('Provide a useful description for this dataset');
        await user.clear(input);
        await user.type(input, edited);
        await user.click(screen.getByRole('button', { name: /save/i }));
        await waitFor(() =>
          expect(patch.started).toHaveBeenCalledExactlyOnceWith({ description: edited })
        );
        await waitFor(() => expectDescription(edited));
        expect(screen.queryByRole('dialog', { name: 'Edit Dataset' })).not.toBeInTheDocument();

        patch.release();
        await waitFor(() => expect(refetch.started).toHaveBeenCalled());
        if (!succeeds) {
          expect(await screen.findByTestId('mock-toast-error')).toHaveTextContent(rejected);
          expect(screen.getAllByTestId('mock-toast-error')).toHaveLength(1);
          expectDescription(original.description);
        }
        refetch.release();
        await waitFor(() => expect(queryClient.isMutating()).toBe(0));
        expectDescription(succeeds ? authoritative : original.description);
        if (!succeeds) {
          await user.click(screen.getByRole('button', { name: 'Reopen editor' }));
          expect(
            screen.getByPlaceholderText('Provide a useful description for this dataset')
          ).toHaveValue(edited);
          await user.click(screen.getByRole('button', { name: /cancel/i }));
          await user.click(screen.getByRole('button', { name: 'Reopen editor' }));
          const retryInput = screen.getByPlaceholderText(
            'Provide a useful description for this dataset'
          );
          expect(retryInput).toHaveValue(original.description);
          await user.clear(retryInput);
          await user.type(retryInput, edited);
          await user.click(screen.getByRole('button', { name: /save/i }));
          await waitFor(() =>
            expect(patch.started).toHaveBeenNthCalledWith(2, { description: edited })
          );
          await waitFor(() => {
            expectDescription(authoritative);
            expect(screen.queryByRole('dialog', { name: 'Edit Dataset' })).not.toBeInTheDocument();
          });
        }
      } finally {
        unmount();
        patch.release();
        refetch.release();
        queryClient.clear();
      }
    });

    it('does not close a reopened edit dialog when the earlier save finishes refetching', async () => {
      const { patch, refetch } = mockDescriptionUpdate(true);
      const close = vi.fn();
      function ReopenEditor() {
        const [open, setOpen] = useState(true);
        return (
          <>
            <FilesetDescriptions />
            <button type="button" onClick={() => setOpen(true)}>
              Reopen editor
            </button>
            <DatasetCreateModal
              open={open}
              onClose={() => {
                close();
                setOpen(false);
              }}
              mode={DatasetCreateModalMode.Edit}
              dataset={original}
            />
          </>
        );
      }

      const { unmount } = render(
        <Wrapper>
          <ReopenEditor />
        </Wrapper>
      );
      try {
        await screen.findByText(`Detail: ${original.description}`);
        const user = userEvent.setup();
        const input = screen.getByPlaceholderText('Provide a useful description for this dataset');
        await user.clear(input);
        await user.type(input, edited);
        await user.click(screen.getByRole('button', { name: /save/i }));
        await waitFor(() => expect(patch.started).toHaveBeenCalledOnce());

        patch.release();
        await waitFor(() => expect(refetch.started).toHaveBeenCalled());
        await user.click(screen.getByRole('button', { name: 'Reopen editor' }));
        expect(await screen.findByRole('dialog', { name: 'Edit Dataset' })).toBeVisible();

        await act(async () => refetch.release());
        await waitFor(() => expect(queryClient.isMutating()).toBe(0));
        expect(await screen.findByTestId('mock-toast-success')).toHaveTextContent(
          'Dataset updated successfully'
        );
        expect(close).toHaveBeenCalledOnce();
        expect(screen.getByRole('dialog', { name: 'Edit Dataset' })).toBeVisible();
      } finally {
        unmount();
        patch.release();
        refetch.release();
        queryClient.clear();
      }
    });

    it('should send PATCH with updated description when form is submitted', async () => {
      const user = userEvent.setup();
      const dataset: Dataset = {
        id: 'test-id',
        name: 'test-dataset',
        workspace: 'test-workspace',
        description: 'Original description',
        purpose: 'dataset',
        storage: { type: 'local', path: '/data' } as const,
        metadata: {},
        custom_fields: {},
        project: 'test-project',
        created_at: '2024-01-01T00:00:00Z',
        updated_at: '2024-01-01T00:00:00Z',
      };

      let capturedBody: Record<string, unknown> | undefined;
      server.use(
        http.patch(
          `${PLATFORM_BASE_URL}/apis/files/v2/workspaces/:workspace/filesets/:name`,
          async ({ request, params }) => {
            capturedBody = (await request.json()) as Record<string, unknown>;
            return HttpResponse.json({
              ...dataset,
              description: capturedBody.description,
              workspace: params.workspace as string,
              name: params.name as string,
              updated_at: new Date().toISOString(),
            });
          }
        )
      );

      const onClose = vi.fn();

      render(
        <Wrapper>
          <DatasetCreateModal
            open
            onClose={onClose}
            mode={DatasetCreateModalMode.Edit}
            dataset={dataset}
          />
        </Wrapper>
      );

      const descriptionInput = await screen.findByPlaceholderText(
        'Provide a useful description for this dataset'
      );

      await user.clear(descriptionInput);
      await user.type(descriptionInput, 'Updated description');

      const saveButton = screen.getByRole('button', { name: /save/i });
      await user.click(saveButton);

      await waitFor(() => {
        expect(capturedBody).toEqual({ description: 'Updated description' });
      });

      await waitFor(() => {
        expect(onClose).toHaveBeenCalled();
      });
    });
  });
});
