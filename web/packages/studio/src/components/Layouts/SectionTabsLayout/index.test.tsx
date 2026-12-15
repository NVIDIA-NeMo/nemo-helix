// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { SectionTabsLayout } from '@studio/components/Layouts/SectionTabsLayout';
import { renderRoute } from '@studio/tests/util/render';
import { screen } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { Navigate } from 'react-router';

const TABS = [
  { value: 'new', label: 'Create', href: '/section/new', description: 'Start here.' },
  { value: 'jobs', label: 'Jobs', href: '/section/jobs' },
];

const renderSection = (history: string) =>
  renderRoute(undefined, {
    history,
    routes: [
      {
        path: '/section',
        element: <SectionTabsLayout heading="Section" description="About it." tabs={TABS} />,
        children: [
          { index: true, element: <Navigate to="new" replace /> },
          { path: '/section/new', element: <div>create page</div> },
          { path: '/section/jobs', element: <div>jobs page</div> },
        ],
      },
    ],
  });

describe('SectionTabsLayout', () => {
  it('lands the bare section path on its first tab', async () => {
    renderSection('/section');

    expect(await screen.findByText('create page')).toBeInTheDocument();
    expect(screen.getByRole('tab', { name: 'Create' })).toHaveAttribute('aria-selected', 'true');
  });

  it('opens the tab its URL names', async () => {
    renderSection('/section/jobs');

    expect(await screen.findByText('jobs page')).toBeInTheDocument();
    expect(screen.getByRole('tab', { name: 'Jobs' })).toHaveAttribute('aria-selected', 'true');
  });

  it('moves between tabs by link, keeping the heading and swapping a tab description', async () => {
    renderSection('/section/new');
    await screen.findByText('create page');
    expect(screen.getByTestId('nv-page-header-heading')).toHaveTextContent('Section');
    expect(screen.getByText('Start here.')).toBeInTheDocument();

    await userEvent.click(screen.getByRole('tab', { name: 'Jobs' }));

    expect(await screen.findByText('jobs page')).toBeInTheDocument();
    expect(screen.getByRole('tab', { name: 'Jobs' })).toHaveAttribute('aria-selected', 'true');
    expect(screen.getByTestId('nv-page-header-heading')).toHaveTextContent('Section');
    // Jobs sets no description of its own, so the section's shows.
    expect(screen.getByText('About it.')).toBeInTheDocument();
    expect(screen.queryByText('Start here.')).not.toBeInTheDocument();
  });
});
