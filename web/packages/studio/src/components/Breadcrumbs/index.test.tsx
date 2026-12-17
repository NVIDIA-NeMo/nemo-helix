// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { Breadcrumbs } from '@studio/components/Breadcrumbs';
import { BreadcrumbsProvider } from '@studio/providers/breadcrumbs/BreadcrumbsProvider';
import {
  useBreadcrumbs,
  type BreadcrumbsItemProps,
} from '@studio/providers/breadcrumbs/useBreadcrumbs';
import { renderRoute, screen } from '@studio/tests/util/render';
import type { FC } from 'react';

const SetCrumbs: FC<{ items: BreadcrumbsItemProps[] }> = ({ items }) => {
  useBreadcrumbs({ items });
  return null;
};

const renderCrumbs = (items: BreadcrumbsItemProps[]) =>
  renderRoute(
    <BreadcrumbsProvider>
      <SetCrumbs items={items} />
      <Breadcrumbs />
    </BreadcrumbsProvider>,
    { history: '/workspaces/default/agents/optimizations/sweep-3' }
  );

describe('Breadcrumbs', () => {
  it('strips the query string by default, so an "up" link does not leak detail state', () => {
    renderCrumbs([{ slotLabel: 'Agents', href: '/workspaces/default/agents?tab=optimizations' }]);

    expect(screen.getByRole('link', { name: 'Agents' })).toHaveAttribute(
      'href',
      '/workspaces/default/agents'
    );
  });

  it('keeps the query string when the item opts in with preserveQuery', () => {
    renderCrumbs([
      {
        slotLabel: 'Optimizations',
        href: '/workspaces/default/agents/email-analyzer?tab=optimizations',
        preserveQuery: true,
      },
    ]);

    // Without this the parent route falls back to its default tab — the bug this flag exists for.
    expect(screen.getByRole('link', { name: 'Optimizations' })).toHaveAttribute(
      'href',
      '/workspaces/default/agents/email-analyzer?tab=optimizations'
    );
  });

  it('renders an item without an href as plain text, not a link', () => {
    renderCrumbs([
      { slotLabel: 'Agents', href: '/workspaces/default/agents' },
      { slotLabel: 'Trace abc' },
    ]);

    expect(screen.getByText('Trace abc')).toBeInTheDocument();
    expect(screen.queryByRole('link', { name: 'Trace abc' })).not.toBeInTheDocument();
  });
});
