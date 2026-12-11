// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import {
  preloadRoute,
  registerPreloadRoutes,
} from '@studio/components/CommandPalette/preloadRoute';
import { MAX_RECENTS, pushRecent } from '@studio/components/CommandPalette/recents';
import { lazy, type FC } from 'react';

describe('preloadRoute', () => {
  it('starts the import of every lazy component on the matched route branch', () => {
    const loadLayout = vi.fn(() => new Promise<{ default: FC }>(() => {}));
    const loadDetail = vi.fn(() => new Promise<{ default: FC }>(() => {}));
    const loadOther = vi.fn(() => new Promise<{ default: FC }>(() => {}));
    const Layout = lazy(loadLayout);
    const Detail = lazy(loadDetail);
    const Other = lazy(loadOther);
    registerPreloadRoutes([
      {
        path: '/workspaces/:workspace',
        element: <Layout />,
        children: [
          { path: 'agents/:agentName', element: <Detail /> },
          { path: 'jobs', element: <Other /> },
        ],
      },
    ]);

    preloadRoute('/workspaces/w/agents/bot?tab=chat');

    expect(loadLayout).toHaveBeenCalledTimes(1);
    expect(loadDetail).toHaveBeenCalledTimes(1);
    expect(loadOther).not.toHaveBeenCalled();
  });

  it('ignores eager elements and unknown paths', () => {
    registerPreloadRoutes([{ path: '/eager', element: <div /> }]);
    expect(() => preloadRoute('/eager')).not.toThrow();
    expect(() => preloadRoute('/nowhere')).not.toThrow();
  });
});

describe('pushRecent', () => {
  it('puts the newest first, dedupes by id, and caps the list', () => {
    const many = Array.from({ length: MAX_RECENTS }, (_, i) => ({ id: `${i}`, title: `${i}` }));
    const next = pushRecent(many, { id: '3', title: 'three again' });
    expect(next[0]).toEqual({ id: '3', title: 'three again' });
    expect(next.filter((entry) => entry.id === '3')).toHaveLength(1);
    expect(next).toHaveLength(MAX_RECENTS);

    expect(pushRecent(many, { id: 'new', title: 'new' })).toHaveLength(MAX_RECENTS);
  });
});
