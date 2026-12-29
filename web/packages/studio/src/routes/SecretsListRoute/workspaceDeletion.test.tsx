// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { DEFAULT_WORKSPACE } from '@nemo/common/src/models/constants';
import type { HelixSecretResponsesPage } from '@nemo/sdk/generated/platform/schema';
import { PLATFORM_BASE_URL } from '@studio/constants/environment';
import { ROUTES } from '@studio/constants/routes';
import { server } from '@studio/mocks/node';
import { SecretsListRoute } from '@studio/routes/SecretsListRoute';
import { menuFor } from '@studio/tests/util/menuFor';
import { TestProviders } from '@studio/tests/util/TestProviders';
import { act, render, screen, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { http, HttpResponse } from 'msw';
import { createMemoryRouter } from 'react-router';
import { RouterProvider } from 'react-router/dom';

vi.mock('@studio/components/CommandPalette/pageCommands', () => ({ usePageCommands: vi.fn() }));

it('dismisses the old workspace delete confirmation on navigation to another workspace', async () => {
  const otherWorkspace = 'other-workspace';
  const secretName = 'shared-api-key';
  const confirmation = `Delete secret '${secretName}'?`;
  const user = userEvent.setup();
  server.use(
    http.get(`${PLATFORM_BASE_URL}/apis/secrets/v2/workspaces/:workspace/secrets`, ({ params }) => {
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
  render(
    <TestProviders>
      <RouterProvider router={router} />
    </TestProviders>
  );

  const row = await screen.findByRole('row', { name: new RegExp(secretName) });
  expect(within(row).getByText(`Key for ${DEFAULT_WORKSPACE}`)).toBeVisible();
  const trigger = within(row).getByRole('button', { name: 'Open quick actions menu' });
  await user.click(trigger);
  await user.click(within(menuFor(trigger)).getByRole('menuitem', { name: 'Delete' }));
  expect(await screen.findByRole('dialog', { name: confirmation })).toBeVisible();

  await act(async () => router.navigate(`/workspaces/${otherWorkspace}/secrets`));

  expect(await screen.findByText(`Key for ${otherWorkspace}`)).toBeVisible();
  expect(screen.getByText(secretName)).toBeVisible();
  expect(
    screen.queryByRole('dialog', { name: confirmation }),
    'The previous workspace’s confirmation must no longer be available'
  ).not.toBeInTheDocument();
});
