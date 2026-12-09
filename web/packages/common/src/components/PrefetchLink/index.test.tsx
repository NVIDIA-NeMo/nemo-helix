// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { Link, NavLink } from '@nemo/common/src/components/PrefetchLink';
import { prefetchRoute } from '@nemo/common/src/utils/prefetchRoute';
import { render, screen } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import type { ReactNode } from 'react';
import { MemoryRouter, Route, Routes } from 'react-router';

vi.mock('@nemo/common/src/utils/prefetchRoute', () => ({ prefetchRoute: vi.fn() }));

// Renders `children` on a page at /workspaces/w/agents/bot, so relative links have a base.
const renderAtAgentPage = (children: ReactNode) =>
  render(
    <MemoryRouter initialEntries={['/workspaces/w/agents/bot']}>
      <Routes>
        <Route path="/workspaces/:workspace/agents/:name" element={children} />
      </Routes>
    </MemoryRouter>
  );

describe('PrefetchLink', () => {
  afterEach(() => {
    vi.clearAllMocks();
  });

  it("prefetches a Link's page on hover", async () => {
    renderAtAgentPage(<Link to="/workspaces/w/jobs">Jobs</Link>);

    await userEvent.hover(screen.getByRole('link', { name: 'Jobs' }));

    expect(prefetchRoute).toHaveBeenCalledWith('/workspaces/w/jobs');
  });

  it("prefetches a NavLink's page on keyboard focus", async () => {
    renderAtAgentPage(<NavLink to="/workspaces/w/jobs">Jobs</NavLink>);

    await userEvent.tab();

    expect(screen.getByRole('link', { name: 'Jobs' })).toHaveFocus();
    expect(prefetchRoute).toHaveBeenCalledWith('/workspaces/w/jobs');
  });

  it.each(['route', 'path'] as const)(
    'prefetches the page a relative link opens (relative="%s"), without its query or hash',
    async (relative) => {
      renderAtAgentPage(
        <Link to="../other?tab=chat#top" relative={relative}>
          Other
        </Link>
      );
      const link = screen.getByRole('link', { name: 'Other' });

      await userEvent.hover(link);

      const opens = new URL(link.getAttribute('href') ?? '', 'http://studio.test').pathname;
      expect(prefetchRoute).toHaveBeenCalledWith(opens);
    }
  );

  it("still runs the link's own hover and focus handlers", async () => {
    const onMouseEnter = vi.fn();
    const onFocus = vi.fn();
    renderAtAgentPage(
      <Link to="/workspaces/w/jobs" onMouseEnter={onMouseEnter} onFocus={onFocus}>
        Jobs
      </Link>
    );

    await userEvent.hover(screen.getByRole('link', { name: 'Jobs' }));
    await userEvent.tab();

    expect(onMouseEnter).toHaveBeenCalledTimes(1);
    expect(onFocus).toHaveBeenCalledTimes(1);
  });

  it.each([
    ['leaves the app', <Link to="https://example.com/docs">Docs</Link>],
    [
      'reloads the document',
      <Link to="/workspaces/w/jobs" reloadDocument>
        Docs
      </Link>,
    ],
  ])('does not prefetch a link that %s', async (_case, link) => {
    renderAtAgentPage(link);

    await userEvent.hover(screen.getByRole('link', { name: 'Docs' }));

    expect(prefetchRoute).not.toHaveBeenCalled();
  });
});
