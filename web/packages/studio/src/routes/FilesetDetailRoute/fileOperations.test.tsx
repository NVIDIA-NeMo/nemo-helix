// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { DEFAULT_WORKSPACE } from '@nemo/common/src/models/constants';
import {
  getFilesDownloadFileQueryKey,
  getFilesListFilesetFilesQueryKey,
  useFilesDownloadFile,
} from '@nemo/sdk/generated/platform/files';
import type {
  FilesetFileOutput,
  ListFilesetFilesResponse,
} from '@nemo/sdk/generated/platform/schema';
import { queryClient } from '@studio/api/queryClient';
import { ROUTE_PARAMS, ROUTES } from '@studio/constants/routes';
import { dataset } from '@studio/mocks/datasets';
import { customizationFiles } from '@studio/mocks/datasets/files';
import { holdResponse } from '@studio/mocks/holdResponse';
import { mockApiUrl } from '@studio/mocks/mockApiUrl';
import { server } from '@studio/mocks/node';
import { FilesetDetailRoute } from '@studio/routes/FilesetDetailRoute';
import { FilesetDetailTabContent } from '@studio/routes/FilesetDetailRoute/FilesetDetailTabContent';
import { TestProviders } from '@studio/tests/util/TestProviders';
import { QueryClientProvider } from '@tanstack/react-query';
import { act, render, renderHook, screen, waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { http, HttpResponse } from 'msw';
import { createMemoryRouter, RouterProvider } from 'react-router';

const selected = { ...customizationFiles[0], path: 'archive.zip' };
const unrelated = { ...customizationFiles[1], path: 'unrelated.json' };
const filesUrl = `/workspaces/${DEFAULT_WORKSPACE}/filesets/${dataset.name}/files`;
const fileUrl = (path: string) =>
  mockApiUrl(
    getFilesDownloadFileQueryKey,
    DEFAULT_WORKSPACE,
    dataset.name,
    encodeURIComponent(path)
  );
const conflict = 'File is protected by a retention policy';

function mockDelete(succeeds: boolean, target = selected, other = unrelated) {
  const deletion = holdResponse();
  let files = [target, other];
  server.use(
    http.get(mockApiUrl(getFilesListFilesetFilesQueryKey, DEFAULT_WORKSPACE, dataset.name), () =>
      HttpResponse.json({ data: files })
    ),
    http.delete(fileUrl(target.path), async () => {
      deletion.started();
      await deletion.gate;
      if (!succeeds) {
        return HttpResponse.json({ detail: conflict }, { status: 409 });
      }
      files = [other];
      return HttpResponse.json(target);
    })
  );
  return deletion;
}

function renderFiles({ legacyDatasetId = false } = {}) {
  const pathPrefix = legacyDatasetId ? `/:${ROUTE_PARAMS.filesetId}` : '';
  const urlPrefix = legacyDatasetId
    ? `/${encodeURIComponent(`${DEFAULT_WORKSPACE}/${dataset.name}`)}`
    : '';
  const url = `${urlPrefix}${filesUrl}`;
  const router = createMemoryRouter(
    [
      {
        path: `${pathPrefix}${ROUTES.workspace.filesetDetail}`,
        element: <FilesetDetailRoute />,
        children: [
          {
            path: `${pathPrefix}${ROUTES.workspace.filesetDetailTab}`,
            element: <FilesetDetailTabContent />,
          },
        ],
      },
    ],
    { initialEntries: [url] }
  );
  return {
    ...render(
      <QueryClientProvider client={queryClient}>
        <RouterProvider router={router} />
      </QueryClientProvider>,
      { wrapper: TestProviders }
    ),
    router,
    url,
  };
}

async function confirmDelete(user: ReturnType<typeof userEvent.setup>, path = selected.path) {
  const dialog = await screen.findByRole('dialog', { name: `Delete file '${path}'?` });
  await user.click(within(dialog).getByRole('button', { name: 'Delete File' }));
}

async function openPreviewDelete(user: ReturnType<typeof userEvent.setup>) {
  await user.click(await screen.findByRole('button', { name: 'Open file actions menu' }));
  const preview = screen.getByTestId('fileset-files-tab-preview');
  await user.click(within(preview).getByRole('menuitem', { name: 'Delete' }));
}

async function deleteFromRow(user: ReturnType<typeof userEvent.setup>, path: string) {
  const row = await screen.findByRole('row', { name: new RegExp(`Select path ${path}`) });
  await user.click(within(row).getByTestId('quick-actions-menu-trigger'));
  await user.click(within(row).getByRole('menuitem', { name: 'Delete' }));
  await confirmDelete(user, path);
}

async function submitUpload(
  user: ReturnType<typeof userEvent.setup>,
  files: File[],
  folder?: string
) {
  await user.click(screen.getByRole('button', { name: 'Upload File' }));
  const dialog = await screen.findByRole('dialog', { name: 'Upload files' });
  if (folder) {
    await user.click(within(dialog).getByRole('combobox', { name: 'Upload destination folder' }));
    await user.click(await screen.findByRole('option', { name: folder }));
  }
  await user.upload(within(dialog).getByLabelText('Upload files'), files);
  await user.click(within(dialog).getByRole('button', { name: 'Upload' }));
}

describe('FilesetDetailRoute file deletion', () => {
  it('optimistically hides only the selected file and restores it after a conflict', async () => {
    const deletion = mockDelete(false);
    const { unmount } = renderFiles();
    const user = userEvent.setup();
    const selectedLabel = `Select path ${selected.path}`;
    const unrelatedLabel = `Select path ${unrelated.path}`;
    try {
      await user.click(await screen.findByRole('checkbox', { name: selectedLabel }));
      await user.click(screen.getByRole('button', { name: 'Delete' }));
      expect(deletion.started).not.toHaveBeenCalled();
      await confirmDelete(user);
      await waitFor(() => expect(deletion.started).toHaveBeenCalledOnce());

      expect(screen.queryByRole('checkbox', { name: selectedLabel })).not.toBeInTheDocument();
      expect(screen.getByRole('checkbox', { name: unrelatedLabel })).toBeVisible();

      deletion.release();
      expect(await screen.findByRole('checkbox', { name: selectedLabel })).toBeVisible();
      expect(await screen.findByTestId('mock-toast-error')).toHaveTextContent(conflict);
      expect(screen.getAllByTestId('mock-toast-error')).toHaveLength(1);
      expect(screen.getByRole('checkbox', { name: unrelatedLabel })).toBeVisible();
    } finally {
      unmount();
      deletion.release();
      queryClient.clear();
    }
  });

  it('keeps the preview open until the confirmed deletion succeeds', async () => {
    const deletion = mockDelete(true);
    const { router, unmount } = renderFiles();
    const user = userEvent.setup();
    try {
      await user.click(await screen.findByText(selected.path));
      await openPreviewDelete(user);
      expect(deletion.started).not.toHaveBeenCalled();
      await confirmDelete(user);
      await waitFor(() => expect(deletion.started).toHaveBeenCalledOnce());

      expect(new URLSearchParams(router.state.location.search).get('file')).toBe(selected.path);
      expect(screen.getByTestId('fileset-files-tab-preview')).toBeInTheDocument();

      deletion.release();
      expect(
        await screen.findByRole('checkbox', { name: `Select path ${unrelated.path}` })
      ).toBeVisible();
      expect(screen.queryByTestId('fileset-files-tab-preview')).not.toBeInTheDocument();
      expect(new URLSearchParams(router.state.location.search).has('file')).toBe(false);
      expect(
        screen.queryByRole('checkbox', { name: `Select path ${selected.path}` })
      ).not.toBeInTheDocument();
    } finally {
      unmount();
      deletion.release();
      queryClient.clear();
    }
  });

  it('does not reveal a second pending delete when the first delete refetches the list', async () => {
    const firstDelete = holdResponse();
    const secondDelete = holdResponse();
    const refetched = { ...selected, path: 'server-added.zip' };
    let files = [selected, unrelated];
    server.use(
      http.get(mockApiUrl(getFilesListFilesetFilesQueryKey, DEFAULT_WORKSPACE, dataset.name), () =>
        HttpResponse.json({ data: files })
      ),
      http.delete(fileUrl(selected.path), async () => {
        firstDelete.started();
        await firstDelete.gate;
        files = [unrelated, refetched];
        return HttpResponse.json(selected);
      }),
      http.delete(fileUrl(unrelated.path), async () => {
        secondDelete.started();
        await secondDelete.gate;
        return HttpResponse.json({ detail: conflict }, { status: 409 });
      })
    );
    const { unmount } = renderFiles();
    const user = userEvent.setup();
    try {
      await deleteFromRow(user, selected.path);
      await waitFor(() => expect(firstDelete.started).toHaveBeenCalledOnce());
      await deleteFromRow(user, unrelated.path);
      await waitFor(() => expect(secondDelete.started).toHaveBeenCalledOnce());

      firstDelete.release();
      expect(
        await screen.findByRole('checkbox', { name: `Select path ${refetched.path}` })
      ).toBeVisible();
      expect(
        screen.queryByRole('checkbox', { name: `Select path ${unrelated.path}` })
      ).not.toBeInTheDocument();

      secondDelete.release();
      expect(
        await screen.findByRole('checkbox', { name: `Select path ${unrelated.path}` })
      ).toBeVisible();
    } finally {
      unmount();
      firstDelete.release();
      secondDelete.release();
      queryClient.clear();
    }
  });

  it('blocks upload and Replace for a pending delete without blocking a different file', async () => {
    const deletion = mockDelete(true);
    const newFile = { ...unrelated, path: 'new-upload.txt' };
    const uploadDeletingFile = vi.fn(() => HttpResponse.json(selected));
    const uploadNewFile = vi.fn(() => HttpResponse.json(newFile));
    server.use(
      http.put(fileUrl(selected.path), uploadDeletingFile),
      http.put(fileUrl(newFile.path), uploadNewFile)
    );
    const { unmount } = renderFiles();
    const user = userEvent.setup();
    try {
      await deleteFromRow(user, selected.path);
      await waitFor(() => expect(deletion.started).toHaveBeenCalledOnce());

      await submitUpload(user, [
        new File(['replacement'], selected.path),
        new File(['independent upload'], newFile.path),
      ]);

      await waitFor(() => expect(uploadNewFile).toHaveBeenCalledOnce());
      await waitFor(() =>
        expect(screen.queryByRole('dialog', { name: 'Upload files' })).not.toBeInTheDocument()
      );
      expect(uploadDeletingFile).not.toHaveBeenCalled();
      expect(screen.queryByRole('button', { name: 'Replace' })).not.toBeInTheDocument();

      deletion.release();
      await waitFor(() => expect(queryClient.isMutating()).toBe(0));
    } finally {
      unmount();
      deletion.release();
      queryClient.clear();
    }
  });

  it('does not close a newer preview when an earlier preview deletion succeeds', async () => {
    const newer = { ...unrelated, path: 'newer.zip' };
    const deletion = mockDelete(true, selected, newer);
    const { router, unmount } = renderFiles();
    const user = userEvent.setup();
    try {
      await user.click(await screen.findByText(selected.path));
      await openPreviewDelete(user);
      await confirmDelete(user);
      await waitFor(() => expect(deletion.started).toHaveBeenCalledOnce());

      await act(async () => router.navigate(`${filesUrl}?file=${newer.path}`));
      expect(
        within(screen.getByTestId('fileset-files-tab-preview')).getByText(newer.path)
      ).toBeVisible();
      deletion.release();
      await waitFor(() => expect(queryClient.isMutating()).toBe(0));

      expect(new URLSearchParams(router.state.location.search).get('file')).toBe(newer.path);
    } finally {
      unmount();
      deletion.release();
      queryClient.clear();
    }
  });

  it('evicts all ranges for a deleted file without evicting a literal percent-encoded sibling', async () => {
    const nested = { ...selected, path: 'dir/a.png' };
    const literal = { ...unrelated, path: 'dir%2Fa.png' };
    const deletion = mockDelete(true, nested, literal);
    const cached = new Blob(['cached image'], { type: 'image/png' });
    const rangeKey = (path: string, bytes: number) => [
      ...getFilesDownloadFileQueryKey(DEFAULT_WORKSPACE, dataset.name, encodeURIComponent(path)),
      'range',
      bytes,
    ];
    queryClient.setQueryData(rangeKey(nested.path, 128), cached);
    queryClient.setQueryData(rangeKey(nested.path, 256), cached);
    queryClient.setQueryData(rangeKey(literal.path, 128), cached);
    queryClient.setQueryData(
      getFilesDownloadFileQueryKey(DEFAULT_WORKSPACE, dataset.name, literal.path),
      cached
    );
    const { unmount } = renderFiles();
    const user = userEvent.setup();
    try {
      await user.click(await screen.findByText('dir'));
      await deleteFromRow(user, nested.path);
      await waitFor(() => expect(deletion.started).toHaveBeenCalledOnce());
      deletion.release();
      await waitFor(() => expect(queryClient.isMutating()).toBe(0));

      const { result } = renderHook(
        () =>
          useFilesDownloadFile(DEFAULT_WORKSPACE, dataset.name, literal.path, {
            query: { enabled: false },
          }),
        {
          wrapper: ({ children }) => (
            <QueryClientProvider client={queryClient}>{children}</QueryClientProvider>
          ),
        }
      );
      expect(result.current.data).toBe(cached);
      expect(queryClient.getQueryData(rangeKey(nested.path, 128))).toBeUndefined();
      expect(queryClient.getQueryData(rangeKey(nested.path, 256))).toBeUndefined();
      expect(queryClient.getQueryData(rangeKey(literal.path, 128))).toBe(cached);
    } finally {
      unmount();
      deletion.release();
      queryClient.clear();
    }
  });
});

describe('FilesetDetailRoute file uploads', () => {
  const listUrl = mockApiUrl(getFilesListFilesetFilesQueryKey, DEFAULT_WORKSPACE, dataset.name);

  it('filters pending uploads by search and reconciles successful and rejected files', async () => {
    const success: FilesetFileOutput = { ...selected, path: 'keep-upload.zip' };
    const failure: FilesetFileOutput = { ...unrelated, path: 'failed-upload.zip' };
    const fromServer: FilesetFileOutput = { ...unrelated, path: 'server-added.zip' };
    const successfulPut = holdResponse();
    const failedPut = holdResponse();
    let files = [selected, unrelated];
    server.use(
      http.get(listUrl, () => HttpResponse.json<ListFilesetFilesResponse>({ data: files })),
      http.put(fileUrl(success.path), async () => {
        successfulPut.started();
        await successfulPut.gate;
        files = [...files, success, fromServer];
        return HttpResponse.json<FilesetFileOutput>(success);
      }),
      http.put(fileUrl(failure.path), async () => {
        failedPut.started();
        await failedPut.gate;
        return HttpResponse.json({ detail: 'Rejected upload' }, { status: 409 });
      })
    );
    const { unmount } = renderFiles();
    const user = userEvent.setup();
    try {
      await screen.findByText(selected.path);
      await submitUpload(user, [
        new File(['successful file'], success.path),
        new File(['rejected file'], failure.path),
      ]);
      await waitFor(() => {
        expect(successfulPut.started).toHaveBeenCalledOnce();
        expect(failedPut.started).toHaveBeenCalledOnce();
      });
      const successLabel = `Select path ${success.path}`;
      const failureLabel = `Select path ${failure.path}`;
      expect(await screen.findByRole('checkbox', { name: successLabel })).toBeVisible();
      expect(screen.getByRole('checkbox', { name: failureLabel })).toBeVisible();

      const search = screen.getByPlaceholderText('Search');
      await user.type(search, 'keep-upload');
      expect(await screen.findByRole('checkbox', { name: successLabel })).toBeVisible();
      await waitFor(() =>
        expect(screen.queryByRole('checkbox', { name: failureLabel })).not.toBeInTheDocument()
      );

      const selectAll = screen.getByRole('checkbox', { name: 'Select all files and directories' });
      expect(selectAll).not.toBeChecked();
      expect(selectAll).toBeDisabled();

      await user.clear(search);
      expect(await screen.findByRole('checkbox', { name: failureLabel })).toBeVisible();
      await act(async () => failedPut.release());
      expect(screen.getByRole('checkbox', { name: successLabel })).toBeDisabled();
      successfulPut.release();

      expect(await screen.findByText(fromServer.path)).toBeVisible();
      expect(screen.getByRole('checkbox', { name: successLabel })).toBeVisible();
      expect(screen.queryByRole('checkbox', { name: failureLabel })).not.toBeInTheDocument();
      expect(await screen.findByTestId('mock-toast-error')).toBeVisible();
    } finally {
      unmount();
      successfulPut.release();
      failedPut.release();
      queryClient.clear();
    }
  });

  it('keeps an overwrite pending after visiting another preview and returning', async () => {
    const otherPreview = { ...unrelated, path: 'other-preview.zip' };
    const overwrite = holdResponse();
    server.use(
      http.get(listUrl, () =>
        HttpResponse.json<ListFilesetFilesResponse>({ data: [selected, otherPreview] })
      ),
      http.put(fileUrl(selected.path), async () => {
        overwrite.started();
        await overwrite.gate;
        return HttpResponse.json<FilesetFileOutput>(selected);
      })
    );
    const { router, unmount } = renderFiles();
    const user = userEvent.setup();
    const selectFile = { name: `Select path ${selected.path}` };
    try {
      await screen.findByRole('checkbox', selectFile);
      await submitUpload(user, [new File(['replacement'], selected.path)]);
      await user.click(await screen.findByRole('button', { name: 'Replace' }));
      await waitFor(() => expect(overwrite.started).toHaveBeenCalledOnce());
      expect(screen.getByRole('checkbox', selectFile)).toBeDisabled();

      await user.click(screen.getByText(otherPreview.path));
      expect(await screen.findByTestId('fileset-files-tab-preview')).toBeVisible();
      await act(async () => router.navigate(filesUrl));
      expect(await screen.findByRole('checkbox', selectFile)).toBeDisabled();

      overwrite.release();
      await waitFor(() => expect(screen.getByRole('checkbox', selectFile)).toBeEnabled());
    } finally {
      unmount();
      overwrite.release();
      queryClient.clear();
    }
  });

  it('does not delete an actively uploading file through its parent folder', async () => {
    const folder = 'dir';
    const existing = { ...selected, path: `${folder}/existing.zip` };
    const pending = { ...unrelated, path: `${folder}/pending.zip` };
    const upload = holdResponse();
    const deletePending = vi.fn(() => HttpResponse.json<FilesetFileOutput>(pending));
    server.use(
      http.get(listUrl, () =>
        HttpResponse.json<ListFilesetFilesResponse>({ data: [existing, pending] })
      ),
      http.put(fileUrl(pending.path), async () => {
        upload.started();
        await upload.gate;
        return HttpResponse.json<FilesetFileOutput>(pending);
      }),
      http.delete(fileUrl(existing.path), () => HttpResponse.json<FilesetFileOutput>(existing)),
      http.delete(fileUrl(pending.path), deletePending)
    );
    const { unmount } = renderFiles();
    const user = userEvent.setup();
    try {
      await screen.findByText(folder);
      await submitUpload(user, [new File(['uploading'], 'pending.zip')], folder);
      await user.click(await screen.findByRole('button', { name: 'Replace' }));
      await waitFor(() => expect(upload.started).toHaveBeenCalledOnce());
      const row = screen.getByRole('row', { name: /Select path dir/ });
      await user.click(within(row).getByTestId('quick-actions-menu-trigger'));
      await user.click(within(row).getByRole('menuitem', { name: 'Delete' }));
      const dialog = await screen.findByRole('dialog', { name: `Delete folder '${folder}'?` });
      await user.click(within(dialog).getByRole('button', { name: 'Delete Folder' }));
      await waitFor(() =>
        expect(
          screen.queryByRole('dialog', { name: `Delete folder '${folder}'?` })
        ).not.toBeInTheDocument()
      );
      expect(deletePending).not.toHaveBeenCalled();

      upload.release();
      await waitFor(() => expect(queryClient.isMutating()).toBe(0));
    } finally {
      unmount();
      upload.release();
      queryClient.clear();
    }
  });

  it('still offers to replace existing files when a new file from the same batch fails', async () => {
    const failure = { ...unrelated, path: 'failed-new.zip' };
    const replace = vi.fn(() => HttpResponse.json<FilesetFileOutput>(selected));
    server.use(
      http.get(listUrl, () => HttpResponse.json<ListFilesetFilesResponse>({ data: [selected] })),
      http.put(fileUrl(failure.path), () =>
        HttpResponse.json({ detail: 'Rejected upload' }, { status: 409 })
      ),
      http.put(fileUrl(selected.path), replace)
    );
    const { unmount } = renderFiles();
    const user = userEvent.setup();
    try {
      await screen.findByText(selected.path);
      await submitUpload(user, [
        new File(['rejected'], failure.path),
        new File(['replacement'], selected.path),
      ]);
      const confirm = await screen.findByRole('button', { name: 'Replace' });
      expect(replace).not.toHaveBeenCalled();
      await user.click(confirm);
      await waitFor(() => expect(replace).toHaveBeenCalledOnce());
      await waitFor(() => expect(queryClient.isMutating()).toBe(0));
    } finally {
      unmount();
      queryClient.clear();
    }
  });

  it('keeps one overwrite row and does not open its preview while the upload is pending', async () => {
    const overwrite = holdResponse();
    server.use(
      http.get(listUrl, () =>
        HttpResponse.json<ListFilesetFilesResponse>({ data: [selected, unrelated] })
      ),
      http.put(fileUrl(selected.path), async () => {
        overwrite.started();
        await overwrite.gate;
        return HttpResponse.json<FilesetFileOutput>(selected);
      })
    );
    const { router, unmount } = renderFiles();
    const user = userEvent.setup();
    try {
      await screen.findByText(selected.path);
      await submitUpload(user, [new File(['replacement'], selected.path)]);
      await user.click(await screen.findByRole('button', { name: 'Replace' }));
      await waitFor(() => expect(overwrite.started).toHaveBeenCalledOnce());

      expect(
        screen.getAllByRole('checkbox', { name: `Select path ${selected.path}` })
      ).toHaveLength(1);
      const row = screen.getByRole('row', { name: /Select path archive\.zip/ });
      await user.click(within(row).getByText(selected.path));
      expect(new URLSearchParams(router.state.location.search).has('file')).toBe(false);
      expect(screen.queryByTestId('fileset-files-tab-preview')).not.toBeInTheDocument();

      overwrite.release();
      await waitFor(() => expect(queryClient.isMutating()).toBe(0));
    } finally {
      unmount();
      overwrite.release();
      queryClient.clear();
    }
  });
});

async function submitRename(
  user: ReturnType<typeof userEvent.setup>,
  scope: HTMLElement,
  path: string
) {
  await user.click(within(scope).getByTestId('quick-actions-menu-trigger'));
  await user.click(within(scope).getByRole('menuitem', { name: 'Rename' }));
  const dialog = await screen.findByRole('dialog', { name: 'Edit File' });
  const name = within(dialog).getByRole('textbox', { name: 'Name' });
  await user.clear(name);
  await user.type(name, path);
  await user.click(within(dialog).getByRole('button', { name: 'Save' }));
}

async function submitMove(
  user: ReturnType<typeof userEvent.setup>,
  destination: string,
  create = true
) {
  await user.click(screen.getByRole('button', { name: 'Move' }));
  const dialog = await screen.findByRole('dialog', { name: 'Move' });
  await user.click(within(dialog).getByRole('combobox', { name: 'Folder' }));
  await user.click(
    await screen.findByRole('option', { name: create ? 'New Folder' : destination })
  );
  if (create) {
    await user.type(within(dialog).getByRole('textbox', { name: 'Folder Name' }), destination);
  }
  await user.click(within(dialog).getByRole('button', { name: 'Move' }));
}

describe('FilesetDetailRoute file moves', () => {
  const listUrl = mockApiUrl(getFilesListFilesetFilesQueryKey, DEFAULT_WORKSPACE, dataset.name);

  it('shows Renaming while pending and reconciles both paths if deleting the original fails', async () => {
    const renamed: FilesetFileOutput = { ...selected, path: 'renamed.zip' };
    const deletion = holdResponse();
    let files = [selected, unrelated];
    server.use(
      http.get(listUrl, () => HttpResponse.json<ListFilesetFilesResponse>({ data: files })),
      http.get(fileUrl(selected.path), () => HttpResponse.text('file contents')),
      http.put(fileUrl(renamed.path), () => {
        files = [...files, renamed];
        return HttpResponse.json<FilesetFileOutput>(renamed);
      }),
      http.delete(fileUrl(selected.path), async () => {
        deletion.started();
        await deletion.gate;
        return HttpResponse.json({ detail: conflict }, { status: 409 });
      })
    );

    const { unmount } = renderFiles();
    const user = userEvent.setup();
    try {
      const source = await screen.findByRole('row', { name: /Select path archive\.zip/ });
      await submitRename(user, source, renamed.path);
      await waitFor(() => expect(deletion.started).toHaveBeenCalledOnce());

      expect.soft(within(source).queryByRole('progressbar', { name: /renaming/i })).toBeVisible();
      expect(
        screen.queryByRole('checkbox', { name: `Select path ${renamed.path}` })
      ).not.toBeInTheDocument();

      deletion.release();
      expect.soft(await screen.findByTestId('mock-toast-error')).toHaveTextContent(conflict);
      expect(
        await screen.findByRole('checkbox', { name: `Select path ${renamed.path}` })
      ).toBeInTheDocument();
      expect(
        screen.getByRole('checkbox', { name: `Select path ${selected.path}` })
      ).toBeInTheDocument();
      expect(screen.getAllByTestId('mock-toast-error')).toHaveLength(1);
      expect(screen.queryByTestId('mock-toast-success')).not.toBeInTheDocument();
    } finally {
      unmount();
      deletion.release();
      queryClient.clear();
    }
  });

  it('shows Moving while pending and reflects a partial multi-move without reporting success', async () => {
    const destination = 'moved';
    const moved: FilesetFileOutput = { ...selected, path: `${destination}/${selected.path}` };
    const failedPath = `${destination}/${unrelated.path}`;
    const copying = holdResponse();
    let files = [selected, unrelated];
    server.use(
      http.get(listUrl, () => HttpResponse.json<ListFilesetFilesResponse>({ data: files })),
      http.get(fileUrl(selected.path), () => HttpResponse.text('first file contents')),
      http.get(fileUrl(unrelated.path), () => HttpResponse.text('second file contents')),
      http.put(fileUrl(moved.path), async () => {
        copying.started();
        await copying.gate;
        files = [...files, moved];
        return HttpResponse.json<FilesetFileOutput>(moved);
      }),
      http.delete(fileUrl(selected.path), () => {
        files = files.filter(({ path }) => path !== selected.path);
        return HttpResponse.json<FilesetFileOutput>(selected);
      }),
      http.put(fileUrl(failedPath), () =>
        HttpResponse.json({ detail: 'Destination rejected' }, { status: 409 })
      )
    );

    const { unmount } = renderFiles();
    const user = userEvent.setup();
    try {
      await user.click(
        await screen.findByRole('checkbox', { name: `Select path ${selected.path}` })
      );
      await user.click(screen.getByRole('checkbox', { name: `Select path ${unrelated.path}` }));
      await submitMove(user, destination);
      await waitFor(() => expect(copying.started).toHaveBeenCalledOnce());

      expect.soft(screen.queryAllByRole('progressbar', { name: /moving/i })).toHaveLength(2);
      expect(
        screen.queryByRole('checkbox', { name: `Select path ${destination}` })
      ).not.toBeInTheDocument();

      copying.release();
      expect(await screen.findByTestId('mock-toast-error')).toBeVisible();
      await user.click(await screen.findByText(destination));
      expect(
        await screen.findByRole('checkbox', { name: `Select path ${moved.path}` })
      ).toBeInTheDocument();
      expect(
        screen.queryByRole('checkbox', { name: `Select path ${selected.path}` })
      ).not.toBeInTheDocument();
      expect(
        screen.getByRole('checkbox', { name: `Select path ${unrelated.path}` })
      ).toBeInTheDocument();
      expect(
        screen.queryByRole('checkbox', { name: `Select path ${failedPath}` })
      ).not.toBeInTheDocument();
      expect(screen.queryByTestId('mock-toast-success')).not.toBeInTheDocument();
    } finally {
      unmount();
      copying.release();
      queryClient.clear();
    }
  });

  it('rejects a move with duplicate destination basenames before writing either file', async () => {
    const first = { ...selected, path: 'one/shared.zip' };
    const second = { ...unrelated, path: 'two/shared.zip' };
    const put = vi.fn(() =>
      HttpResponse.json<FilesetFileOutput>({ ...first, path: 'target/shared.zip' })
    );
    const remove = vi.fn(() => HttpResponse.json<FilesetFileOutput>(first));
    server.use(
      http.get(listUrl, () =>
        HttpResponse.json<ListFilesetFilesResponse>({ data: [first, second] })
      ),
      http.get(fileUrl(first.path), () => HttpResponse.text('first')),
      http.get(fileUrl(second.path), () => HttpResponse.text('second')),
      http.put(fileUrl('target/shared.zip'), put),
      http.delete(fileUrl(first.path), remove),
      http.delete(fileUrl(second.path), remove)
    );
    const { unmount } = renderFiles();
    const user = userEvent.setup();
    try {
      await screen.findByText('one');
      await user.type(screen.getByPlaceholderText('Search'), 'shared.zip');
      for (const file of [first, second]) {
        await user.click(await screen.findByRole('checkbox', { name: `Select path ${file.path}` }));
      }
      await submitMove(user, 'target');
      await waitFor(() => {
        expect(put).not.toHaveBeenCalled();
        expect(remove).not.toHaveBeenCalled();
        expect(screen.queryByTestId('mock-toast-success')).not.toBeInTheDocument();
        expect(screen.getByTestId('mock-toast-error')).toBeVisible();
      });
    } finally {
      unmount();
      queryClient.clear();
    }
  });

  it('blocks upload and Replace for the source of a pending rename', async () => {
    const renamed = { ...selected, path: 'new-name.zip' };
    const copying = holdResponse();
    const uploadSource = vi.fn(() => HttpResponse.json<FilesetFileOutput>(selected));
    server.use(
      http.get(listUrl, () =>
        HttpResponse.json<ListFilesetFilesResponse>({ data: [selected, unrelated] })
      ),
      http.get(fileUrl(selected.path), () => HttpResponse.text('original')),
      http.put(fileUrl(renamed.path), async () => {
        copying.started();
        await copying.gate;
        return HttpResponse.json<FilesetFileOutput>(renamed);
      }),
      http.put(fileUrl(selected.path), uploadSource),
      http.delete(fileUrl(selected.path), () => HttpResponse.json<FilesetFileOutput>(selected))
    );
    const { router, unmount } = renderFiles();
    const user = userEvent.setup();
    try {
      const source = await screen.findByRole('row', { name: /Select path archive\.zip/ });
      await submitRename(user, source, renamed.path);
      await waitFor(() => expect(copying.started).toHaveBeenCalledOnce());

      await act(async () => router.navigate(`${filesUrl}?file=${unrelated.path}`));
      await act(async () => router.navigate(filesUrl));
      await submitUpload(user, [new File(['replacement'], selected.path)]);
      await waitFor(() =>
        expect(screen.queryByRole('dialog', { name: 'Upload files' })).not.toBeInTheDocument()
      );
      const replace = screen.queryByRole('button', { name: 'Replace' });
      expect.soft(replace).not.toBeInTheDocument();
      if (replace) {
        await user.click(replace);
        await waitFor(() =>
          expect(queryClient.isMutating({ mutationKey: ['filesUploadFile'] })).toBe(0)
        );
      }
      expect(uploadSource).not.toHaveBeenCalled();

      copying.release();
      await waitFor(() => expect(queryClient.isMutating()).toBe(0));
    } finally {
      unmount();
      copying.release();
      queryClient.clear();
    }
  });

  it.each([
    { route: 'modern fileset route', legacyDatasetId: false },
    { route: 'legacy ID fixture', legacyDatasetId: true },
  ])('keeps a newer preview selected after rename on the $route', async ({ legacyDatasetId }) => {
    const renamed = { ...selected, path: 'new-name.zip' };
    const newer = { ...unrelated, path: 'newer.zip' };
    const copying = holdResponse();
    let files = [selected, newer];
    server.use(
      http.get(listUrl, () => HttpResponse.json<ListFilesetFilesResponse>({ data: files })),
      http.get(fileUrl(selected.path), () => HttpResponse.text('original')),
      http.put(fileUrl(renamed.path), async () => {
        copying.started();
        await copying.gate;
        files = [...files, renamed];
        return HttpResponse.json<FilesetFileOutput>(renamed);
      }),
      http.delete(fileUrl(selected.path), () => {
        files = files.filter((file) => file.path !== selected.path);
        return HttpResponse.json<FilesetFileOutput>(selected);
      })
    );
    const { router, unmount, url } = renderFiles({ legacyDatasetId });
    const user = userEvent.setup();
    try {
      await user.click(await screen.findByText(selected.path));
      await submitRename(
        user,
        await screen.findByTestId('fileset-files-tab-preview'),
        renamed.path
      );
      await waitFor(() => expect(copying.started).toHaveBeenCalledOnce());

      await act(async () => router.navigate(`${url}?file=${newer.path}`));
      expect(
        within(screen.getByTestId('fileset-files-tab-preview')).getByText(newer.path)
      ).toBeVisible();
      copying.release();
      expect(await screen.findByTestId('mock-toast-success')).toBeVisible();
      await waitFor(() => expect(queryClient.isMutating()).toBe(0));

      expect(new URLSearchParams(router.state.location.search).get('file')).toBe(newer.path);
    } finally {
      unmount();
      copying.release();
      queryClient.clear();
    }
  });

  it('counts only files that change paths when moving a mixed selection', async () => {
    const alreadyThere = { ...unrelated, path: 'target/already.zip' };
    const moved = { ...selected, path: `target/${selected.path}` };
    let files = [selected, alreadyThere];
    server.use(
      http.get(listUrl, () => HttpResponse.json<ListFilesetFilesResponse>({ data: files })),
      http.get(fileUrl(selected.path), () => HttpResponse.text('source')),
      http.put(fileUrl(moved.path), () => {
        files = [...files, moved];
        return HttpResponse.json<FilesetFileOutput>(moved);
      }),
      http.delete(fileUrl(selected.path), () => {
        files = files.filter((file) => file.path !== selected.path);
        return HttpResponse.json<FilesetFileOutput>(selected);
      })
    );
    const { unmount } = renderFiles();
    const user = userEvent.setup();
    try {
      await user.click(
        await screen.findByRole('checkbox', { name: `Select path ${selected.path}` })
      );
      await user.click(screen.getByText('target'));
      await user.click(
        await screen.findByRole('checkbox', { name: `Select path ${alreadyThere.path}` })
      );
      await submitMove(user, 'target', false);

      expect(await screen.findByTestId('mock-toast-success')).toHaveTextContent(
        /^Successfully moved 1 file$/
      );
    } finally {
      unmount();
      queryClient.clear();
    }
  });
});
