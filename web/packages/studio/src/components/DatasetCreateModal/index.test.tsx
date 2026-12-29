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
import { queryClient as appQueryClient } from '@studio/api/queryClient';
import { DatasetCreateModal } from '@studio/components/DatasetCreateModal';
import { DatasetCreateModalMode } from '@studio/components/DatasetCreateModal/constants';
import { useOwnedFirstFilesets } from '@studio/components/FilesetsTable/useOwnedFirstFilesets';
import { PLATFORM_BASE_URL } from '@studio/constants/environment';
import { ROUTE_PARAMS } from '@studio/constants/routes';
import { dataset as fixture } from '@studio/mocks/datasets';
import { mockApiUrl } from '@studio/mocks/mockApiUrl';
import { server } from '@studio/mocks/node';
import { mockUseNavigate, mockUseParams } from '@studio/tests/util/mockUseParams';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { render, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { http, HttpResponse } from 'msw';
import { BrowserRouter } from 'react-router';

vi.mock('@studio/api/datasets/useDatasetCreate', () => ({
  useDatasetCreate: () => ({
    mutateAsync: vi.fn(),
    error: null,
    isPending: false,
    reset: vi.fn(),
  }),
}));

const queryClient = new QueryClient({
  defaultOptions: {
    queries: {
      retry: false,
    },
  },
});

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
  let release!: () => void;
  const gate = new Promise<void>((resolve) => {
    release = resolve;
  });
  const started = vi.fn();
  let stored = original;
  server.use(
    http.get(listUrl, ({ request }) => {
      const params = new URL(request.url).searchParams;
      const isOthersList = params.has('filter');
      const data = isOthersList ? [] : [stored];
      return HttpResponse.json({ data, pagination: { total_results: data.length } });
    }),
    http.get(detailUrl, () => HttpResponse.json(stored)),
    http.patch(detailUrl, async ({ request }) => {
      started(await request.json());
      await gate;
      if (!succeeds) {
        return HttpResponse.json({ detail: rejected }, { status: 422 });
      }
      stored = { ...original, description: authoritative };
      return HttpResponse.json({ ...stored, description: edited });
    })
  );
  return { started, release };
}

describe('DatasetCreateModal', () => {
  beforeEach(() => {
    mockUseParams({
      [ROUTE_PARAMS.workspace]: 'test-workspace',
    });
    mockUseNavigate();
  });
  const Wrapper = ({
    children,
    client = queryClient,
  }: {
    children: React.ReactNode;
    client?: QueryClient;
  }) => (
    <MockToastProvider>
      <QueryClientProvider client={client}>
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
      const patch = mockDescriptionUpdate(succeeds);
      const onClose = vi.fn();
      const { unmount } = render(
        <Wrapper client={appQueryClient}>
          <FilesetDescriptions />
          <DatasetCreateModal
            open
            onClose={onClose}
            mode={DatasetCreateModalMode.Edit}
            dataset={original}
          />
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

        patch.release();
        if (!succeeds) {
          expect(await screen.findByTestId('mock-toast-error')).toHaveTextContent(rejected);
          expect(screen.getAllByTestId('mock-toast-error')).toHaveLength(1);
        }
        await waitFor(() => expectDescription(succeeds ? authoritative : original.description));
      } finally {
        unmount();
        patch.release();
        appQueryClient.clear();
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
