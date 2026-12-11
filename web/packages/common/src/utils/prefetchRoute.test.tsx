// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { prefetchRoute, registerPrefetchRoutes } from '@nemo/common/src/utils/prefetchRoute';
import type { RouteObject } from 'react-router';
import type { Mock } from 'vitest';

type PreloadablePage = (() => null) & { preload: Mock<() => Promise<void>> };

const page = (): PreloadablePage =>
  Object.assign(() => null, { preload: vi.fn(() => Promise.resolve()) });

const Layout = page();
const List = page();
const Detail = page();
const NoMatch = page();
const Eager = () => null;

const routes: RouteObject[] = [
  {
    path: '/workspaces/:workspace',
    element: <Layout />,
    children: [
      { path: 'agents', element: <List /> },
      { path: 'agents/:name', element: <Detail /> },
      { path: 'eager', element: <Eager /> },
    ],
  },
];

describe('prefetchRoute', () => {
  afterEach(() => {
    registerPrefetchRoutes([]);
    vi.clearAllMocks();
  });

  it('preloads the page at the path and every layout above it', () => {
    registerPrefetchRoutes(routes);

    prefetchRoute('/workspaces/w/agents/bot');

    expect(Layout.preload).toHaveBeenCalledTimes(1);
    expect(Detail.preload).toHaveBeenCalledTimes(1);
    expect(List.preload).not.toHaveBeenCalled();
  });

  it('skips pages that cannot preload', () => {
    registerPrefetchRoutes(routes);

    expect(() => prefetchRoute('/workspaces/w/eager')).not.toThrow();
    expect(Layout.preload).toHaveBeenCalledTimes(1);
  });

  it('does nothing for a path no route matches', () => {
    registerPrefetchRoutes(routes);

    prefetchRoute('/nowhere');

    for (const { preload } of [Layout, List, Detail]) {
      expect(preload).not.toHaveBeenCalled();
    }
  });

  it('loads the catch-all page for an unknown path when the tree has one', () => {
    registerPrefetchRoutes([...routes, { path: '*', element: <NoMatch /> }]);

    prefetchRoute('/nowhere');

    expect(NoMatch.preload).toHaveBeenCalledTimes(1);
  });

  it('does nothing before a route tree is registered', () => {
    prefetchRoute('/workspaces/w/agents');

    expect(List.preload).not.toHaveBeenCalled();
  });
});
