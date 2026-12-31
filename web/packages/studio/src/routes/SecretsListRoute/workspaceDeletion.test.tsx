// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { DEFAULT_WORKSPACE } from '@nemo/common/src/models/constants';
import type { HelixSecretResponsesPage } from '@nemo/sdk/generated/platform/schema';
import { PLATFORM_BASE_URL } from '@studio/constants/environment';
import { ROUTES } from '@studio/constants/routes';
import { holdResponse } from '@studio/mocks/holdResponse';
import { server } from '@studio/mocks/node';
import { SecretsListRoute } from '@studio/routes/SecretsListRoute';
import { menuFor } from '@studio/tests/util/menuFor';
import { TestProviders } from '@studio/tests/util/TestProviders';
import { act, render, screen, waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { http, HttpResponse } from 'msw';
import { createMemoryRouter } from 'react-router';
import { RouterProvider } from 'react-router/dom';

vi.mock('@studio/components/CommandPalette/pageCommands', () => ({ usePageCommands: vi.fn() }));

it.each([
  { name: 'dismisses the old workspace confirmation', confirmDelete: false },
  { name: 'keeps the new workspace’s matching row visible during a delete', confirmDelete: true },
])('$name on workspace navigation', async ({ confirmDelete }) => {
  const otherWorkspace = 'other-workspace';
  const secretName = 'shared-api-key';
  const confirmation = `Delete secret '${secretName}'?`;
  const user = userEvent.setup();
  const secretsUrl = `${PLATFORM_BASE_URL}/apis/secrets/v2/workspaces`;
  const deletion = holdResponse();
  server.use(
    http.delete(`${secretsUrl}/${DEFAULT_WORKSPACE}/secrets/${secretName}`, async () => {
      await deletion.gate;
      return HttpResponse.json({ detail: 'This secret is still in use.' }, { status: 409 });
    }),
    http.get(`${secretsUrl}/:workspace/secrets`, ({ params }) => {
      const workspace = String(params.workspace);
      return HttpResponse.json<HelixSecretResponsesPage>({
        data: [{ name: secretName, workspace, description: `Key for ${workspace}` }],
        pagination: {
          page: 1,
          page_size: 50,
          current_page_size: 1,
          total_pages: 1,
          total_results: 1,
        },
      });
    })
  );
  const router = createMemoryRouter(
    [{ path: ROUTES.workspace.secrets, element: <SecretsListRoute /> }],
    { initialEntries: [`/workspaces/${DEFAULT_WORKSPACE}/secrets`] }
  );
  const { unmount } = render(
    <TestProviders>
      <RouterProvider router={router} />
    </TestProviders>
  );

  try {
    const row = await screen.findByRole('row', { name: new RegExp(secretName) });
    expect(within(row).getByText(`Key for ${DEFAULT_WORKSPACE}`)).toBeVisible();
    const trigger = within(row).getByRole('button', { name: 'Open quick actions menu' });
    await user.click(trigger);
    await user.click(within(menuFor(trigger)).getByRole('menuitem', { name: 'Delete' }));
    const dialog = await screen.findByRole('dialog', { name: confirmation });
    expect(dialog).toBeVisible();
    if (confirmDelete) {
      await user.click(within(dialog).getByRole('button', { name: 'Delete Secret' }));
      await waitFor(() => expect(screen.queryByText(secretName)).not.toBeInTheDocument());
    }

    await act(async () => router.navigate(`/workspaces/${otherWorkspace}/secrets`));

    expect(await screen.findByText(`Key for ${otherWorkspace}`)).toBeVisible();
    expect(screen.getByText(secretName)).toBeVisible();
    expect(screen.queryByRole('dialog', { name: confirmation })).not.toBeInTheDocument();
  } finally {
    unmount();
    deletion.release();
  }
});
