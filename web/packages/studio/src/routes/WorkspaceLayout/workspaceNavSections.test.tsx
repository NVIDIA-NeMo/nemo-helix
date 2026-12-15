// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import type {
  NavInputItem,
  NavItem,
  NavSubItem,
} from '@studio/components/Layouts/NavigationDrawer/types';
import { isGroup } from '@studio/components/Layouts/NavigationDrawer/utils';
import { flagDefinitions } from '@studio/constants/featureFlags/featureFlags';
import { isValidElement } from 'react';
import { matchRoutes, Navigate, type RouteObject } from 'react-router';
import type { Mock } from 'vitest';

// Every lazy page becomes an inert stand-in whose preload is a spy, keyed by the component the
// route element renders. The test then sees exactly which pages a row's prefetch touches, without
// importing any page code.
const { preloads } = vi.hoisted(() => ({
  preloads: new Map<unknown, Mock<() => Promise<void>>>(),
}));

vi.mock('@studio/routes/lazyRoute', () => ({
  lazyRoute: () => {
    const preload = vi.fn(() => Promise.resolve());
    const page = Object.assign(() => null, { preload });
    preloads.set(page, preload);
    return page;
  },
}));

const WORKSPACE = 'ws';

interface LinkedRow {
  href: string;
  prefetch?: () => Promise<void>;
}

const linkedRows = (sections: NavInputItem[]): LinkedRow[] =>
  sections
    .flatMap((entry): NavItem[] => (isGroup(entry) ? entry.items : [entry]))
    .flatMap((item): (NavItem | NavSubItem)[] => [item, ...(item.subItems ?? [])])
    .flatMap(({ href, prefetch }) => (href === undefined ? [] : [{ href, prefetch }]));

/** Fresh modules, so feature flags stubbed by the test are read again. */
const loadSideNav = async () => {
  vi.resetModules();
  const [{ routes }, { getWorkspaceNavSections }] = await Promise.all([
    import('@studio/routes/index'),
    import('@studio/routes/WorkspaceLayout/workspaceNavSections'),
  ]);
  return { routes, rows: linkedRows(getWorkspaceNavSections(WORKSPACE, true)) };
};

const pagePreloadOf = (route: RouteObject): Mock[] => {
  const preload = isValidElement(route.element) ? preloads.get(route.element.type) : undefined;
  return preload ? [preload] : [];
};

/**
 * The preloads of every lazy page the router renders for `href`, layouts included. When `href`
 * is a tabbed section whose index redirects to a tab, every tab of that section counts: the
 * user lands on one and is a click from the rest.
 */
const routePagePreloadsAt = (routes: RouteObject[], href: string): Mock[] => {
  const matches = matchRoutes(routes, href) ?? [];
  const pagePreloads = matches.flatMap(({ route }) => pagePreloadOf(route));
  const leaf = matches.at(-1)?.route;
  if (leaf?.index && isValidElement(leaf.element) && leaf.element.type === Navigate) {
    const tabs = matches.at(-2)?.route.children ?? [];
    return [...pagePreloads, ...tabs.flatMap(pagePreloadOf)];
  }
  return pagePreloads;
};

/**
 * Each row's prefetch must load exactly the lazy pages the router renders at its href (plus a
 * tabbed section's other tabs): the same lazy objects (so the router reuses the import), nothing
 * more (so a row never loads a page outside its section), and nothing for a route the tree lacks
 * (which would match only `*`).
 */
const expectEveryRowToPrefetchItsRoutePages = async () => {
  const { routes, rows } = await loadSideNav();
  expect(rows.length).toBeGreaterThan(0);

  for (const { href, prefetch } of rows) {
    const expected = routePagePreloadsAt(routes, href);
    expect(expected.length, `no lazy page renders at ${href}`).toBeGreaterThan(0);
    expect(prefetch, `row ${href} has no prefetch`).toBeDefined();

    for (const preload of preloads.values()) {
      preload.mockClear();
    }
    await prefetch?.();

    const called = [...preloads.values()].filter((preload) => preload.mock.calls.length > 0);
    expect(new Set(called), `prefetch for ${href}`).toEqual(new Set(expected));
  }
  return rows;
};

describe('workspace side-nav prefetch', () => {
  afterEach(() => {
    vi.unstubAllEnvs();
  });

  it('prefetches the very pages each row opens, with the default flags', async () => {
    await expectEveryRowToPrefetchItsRoutePages();
  });

  it('prefetches no page whose feature flag is off', async () => {
    for (const { envVar } of Object.values(flagDefinitions)) {
      vi.stubEnv(envVar, 'false');
    }

    const rows = await expectEveryRowToPrefetchItsRoutePages();

    const hrefs = rows.map((row) => row.href);
    for (const gated of ['guardrails', 'anonymizer', 'dashboard', 'fine-tune', 'experiment']) {
      expect(hrefs).not.toContain(`/workspaces/${WORKSPACE}/${gated}`);
    }
  });
});
