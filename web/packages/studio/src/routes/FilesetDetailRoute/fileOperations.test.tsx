// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { DEFAULT_WORKSPACE } from '@nemo/common/src/models/constants';
import {
  getFilesDownloadFileQueryKey,
  getFilesListFilesetFilesQueryKey,
} from '@nemo/sdk/generated/platform/files';
import { queryClient } from '@studio/api/queryClient';
import { ROUTES } from '@studio/constants/routes';
import { dataset } from '@studio/mocks/datasets';
import { customizationFiles } from '@studio/mocks/datasets/files';
import { mockApiUrl } from '@studio/mocks/mockApiUrl';
import { server } from '@studio/mocks/node';
import { FilesetDetailRoute } from '@studio/routes/FilesetDetailRoute';
import { FilesetDetailTabContent } from '@studio/routes/FilesetDetailRoute/FilesetDetailTabContent';
import { TestProviders } from '@studio/tests/util/TestProviders';
import { QueryClientProvider } from '@tanstack/react-query';
import { render, screen, waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { http, HttpResponse } from 'msw';
import { createMemoryRouter, RouterProvider } from 'react-router';

const selected = { ...customizationFiles[0], path: 'archive.zip' };
const unrelated = { ...customizationFiles[1], path: 'unrelated.json' };
const filesUrl = `/workspaces/${DEFAULT_WORKSPACE}/filesets/${dataset.name}/files`;
const deleteUrl = mockApiUrl(
  getFilesDownloadFileQueryKey,
  DEFAULT_WORKSPACE,
  dataset.name,
  selected.path
);
const conflict = 'File is protected by a retention policy';

function mockDelete(succeeds: boolean) {
  let release!: () => void;
  const gate = new Promise<void>((resolve) => {
    release = resolve;
  });
  const started = vi.fn();
  let files = [selected, unrelated];
  server.use(
    http.get(mockApiUrl(getFilesListFilesetFilesQueryKey, DEFAULT_WORKSPACE, dataset.name), () =>
      HttpResponse.json({ data: files })
    ),
    http.delete(deleteUrl, async () => {
      started();
      await gate;
      if (!succeeds) {
        return HttpResponse.json({ detail: conflict }, { status: 409 });
      }
      files = [unrelated];
      return HttpResponse.json(selected);
    })
  );
  return { started, release };
}

function renderFiles() {
  const router = createMemoryRouter(
    [
      {
        path: ROUTES.workspace.filesetDetail,
        element: <FilesetDetailRoute />,
        children: [
          { path: ROUTES.workspace.filesetDetailTab, element: <FilesetDetailTabContent /> },
        ],
      },
    ],
    { initialEntries: [filesUrl] }
  );
  return {
    ...render(
      <QueryClientProvider client={queryClient}>
        <RouterProvider router={router} />
      </QueryClientProvider>,
      { wrapper: TestProviders }
    ),
    router,
  };
}

async function confirmDelete(user: ReturnType<typeof userEvent.setup>) {
  const dialog = await screen.findByRole('dialog', { name: `Delete file '${selected.path}'?` });
  await user.click(within(dialog).getByRole('button', { name: 'Delete File' }));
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
      await user.click(screen.getByRole('button', { name: 'Delete', exact: true }));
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
      const actions = await screen.findByRole('button', { name: 'Open file actions menu' });
      await user.click(actions);
      const preview = screen.getByTestId('fileset-files-tab-preview');
      await user.click(within(preview).getByRole('menuitem', { name: 'Delete' }));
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
});
