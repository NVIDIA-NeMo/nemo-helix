// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import type { NavInputItem } from '@studio/components/Layouts/NavigationDrawer/types';
import {
  collectNavPrefetchers,
  prefetchHandlers,
} from '@studio/components/Layouts/NavigationDrawer/utils';

const noop = () => Promise.resolve();

describe('prefetchHandlers', () => {
  it('adds no handlers to a row with nothing to prefetch', () => {
    expect(prefetchHandlers(undefined)).toEqual({});
  });

  it('prefetches on mouse enter and on focus', () => {
    const prefetch = vi.fn(noop);
    const { onMouseEnter, onFocus } = prefetchHandlers(prefetch);

    onMouseEnter?.();
    onFocus?.();

    expect(prefetch).toHaveBeenCalledTimes(2);
  });
});

describe('collectNavPrefetchers', () => {
  it('returns each prefetch once, in drawer order, parents before children', () => {
    const dashboard = vi.fn(noop);
    const agents = vi.fn(noop);
    const monitor = vi.fn(noop);
    const jobs = vi.fn(noop);
    const items: NavInputItem[] = [
      { id: 'dashboard', href: '/dashboard', prefetch: dashboard },
      {
        group: 'Agent Development',
        items: [
          {
            id: 'agents',
            href: '/agents',
            prefetch: agents,
            subItems: [{ id: 'monitor', href: '/agents/monitor', prefetch: monitor }],
          },
          // A second row pointing at the same page must not queue it twice.
          { id: 'agents-again', href: '/agents', prefetch: agents },
        ],
      },
      {
        group: 'Workspace',
        items: [
          { id: 'plugin', href: '/plugin' },
          { id: 'jobs', prefetch: jobs },
        ],
      },
    ];

    expect(collectNavPrefetchers(items)).toEqual([dashboard, agents, monitor, jobs]);
  });

  it('returns nothing for a drawer with no prefetches', () => {
    expect(collectNavPrefetchers([{ id: 'plugin', href: '/plugin' }])).toEqual([]);
  });
});
