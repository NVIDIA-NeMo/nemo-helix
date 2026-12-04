// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import {
  collectNavIds,
  findNavHref,
  navItemsToCommands,
  PAGES_GROUP,
} from '@studio/components/CommandPalette/navCommands';
import type { NavInputItem } from '@studio/components/Layouts/NavigationDrawer/types';

const NAV: NavInputItem[] = [
  { items: [{ id: 'dashboard', slotLabel: 'Dashboard', href: '/w/dashboard' }] },
  {
    group: 'Workspace',
    items: [
      { id: 'jobs', slotLabel: 'Jobs', href: '/w/jobs' },
      {
        id: 'parent',
        slotLabel: 'Parent',
        subItems: [{ id: 'child', slotLabel: 'Child', href: '/w/child' }],
      },
      { id: 'rich', slotLabel: <span>Rich</span>, href: '/w/rich' },
      { id: 'jobs-again', slotLabel: 'Jobs Again', href: '/w/jobs' },
    ],
  },
  { id: 'loose', slotLabel: 'Loose', href: '/w/loose' },
];

describe('navItemsToCommands', () => {
  it('turns every linked, plain-text nav row into a page command described by its section', () => {
    expect(
      navItemsToCommands(NAV).map(({ id, label, group, description, href }) => ({
        id,
        label,
        group,
        description,
        href,
      }))
    ).toEqual([
      {
        id: 'page:dashboard',
        label: 'Dashboard',
        group: PAGES_GROUP,
        description: undefined,
        href: '/w/dashboard',
      },
      {
        id: 'page:jobs',
        label: 'Jobs',
        group: PAGES_GROUP,
        description: 'Workspace',
        href: '/w/jobs',
      },
      {
        id: 'page:child',
        label: 'Child',
        group: PAGES_GROUP,
        description: 'Workspace / Parent',
        href: '/w/child',
      },
      {
        id: 'page:loose',
        label: 'Loose',
        group: PAGES_GROUP,
        description: undefined,
        href: '/w/loose',
      },
    ]);
  });

  it('returns nothing for an empty nav', () => {
    expect(navItemsToCommands([])).toEqual([]);
  });
});

describe('collectNavIds', () => {
  it('collects parents, children and loose rows', () => {
    expect(collectNavIds(NAV)).toEqual(
      new Set(['dashboard', 'jobs', 'parent', 'child', 'rich', 'jobs-again', 'loose'])
    );
  });
});

describe('findNavHref', () => {
  it('finds top-level and child links', () => {
    expect(findNavHref(NAV, 'jobs')).toBe('/w/jobs');
    expect(findNavHref(NAV, 'child')).toBe('/w/child');
  });

  it('is undefined for a row without a link or an unknown id', () => {
    expect(findNavHref(NAV, 'parent')).toBeUndefined();
    expect(findNavHref(NAV, 'guardrails')).toBeUndefined();
  });
});
