// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { NoMatchRoute } from '@studio/routes/NoMatchRoute';
import { getWorkspaceDetailsDefaultRoute } from '@studio/routes/utils';
import { LOCATION_DISPLAY_TEST_ID } from '@studio/tests/util/constants';
import { LocationDisplay } from '@studio/tests/util/LocationDisplay';
import { TestProviders } from '@studio/tests/util/TestProviders';
import { render, screen } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { createMemoryRouter, RouterProvider } from 'react-router';

const URL_WORKSPACE = 'url-workspace';

const renderRoute = (initialEntry = '/unknown-404') => {
  const router = createMemoryRouter(
    [
      {
        path: '/',
        element: <LocationDisplay />,
      },
      {
        path: '/workspaces/*',
        element: <LocationDisplay />,
      },
      {
        path: '/workspaces/:workspace/*',
        element: (
          <>
            <LocationDisplay />
            <NoMatchRoute />
          </>
        ),
      },
      {
        path: '*',
        element: <NoMatchRoute />,
      },
    ],
    {
      initialEntries: ['/', initialEntry],
    }
  );
  return render(
    <TestProviders>
      <RouterProvider router={router} />
    </TestProviders>
  );
};
describe('NoMatchRoute', () => {
  it('renders with navigation', async () => {
    renderRoute();
    await screen.findByText('404 Error');
    expect(screen.getByText("Even AI can't find this page!")).toBeInTheDocument();
    expect(
      screen.getByText(
        "If you're logged in, this might be a permissions issue. Check with your Org or Team Admin. Otherwise, you can go back to your previous screen or return home."
      )
    ).toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'Go Back' })).toBeInTheDocument();
    const user = userEvent.setup();
    await user.click(screen.getByRole('button', { name: 'Go Back' }));
    expect(await screen.findByTestId(LOCATION_DISPLAY_TEST_ID)).toHaveTextContent('/');
  });

  it('navigates to the selected workspace home', async () => {
    renderRoute();
    const user = userEvent.setup();
    const homeLink = await screen.findByRole('link', { name: 'Go Home' });
    expect(homeLink).toHaveAttribute('href', getWorkspaceDetailsDefaultRoute('test-workspace'));
    await user.click(homeLink);
    expect(await screen.findByTestId(LOCATION_DISPLAY_TEST_ID)).toHaveTextContent(
      getWorkspaceDetailsDefaultRoute('test-workspace')
    );
  });

  it('navigates to the URL workspace home instead of the selected workspace', async () => {
    renderRoute(`/workspaces/${URL_WORKSPACE}/unknown-404`);
    const user = userEvent.setup();
    const homeLink = await screen.findByRole('link', { name: 'Go Home' });
    expect(homeLink).toHaveAttribute('href', getWorkspaceDetailsDefaultRoute(URL_WORKSPACE));
    await user.click(homeLink);
    expect(await screen.findByTestId(LOCATION_DISPLAY_TEST_ID)).toHaveTextContent(
      getWorkspaceDetailsDefaultRoute(URL_WORKSPACE)
    );
  });
});
