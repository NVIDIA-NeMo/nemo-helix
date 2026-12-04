// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import {
  filterAndGroupCommands,
  scoreCommand,
} from '@studio/components/CommandPalette/filterCommands';
import type { CommandItem } from '@studio/components/CommandPalette/types';

const page = (label: string, extra: Partial<CommandItem> = {}): CommandItem => ({
  id: `page:${label}`,
  label,
  group: 'Pages',
  href: `/${label}`,
  ...extra,
});

const action = (label: string, extra: Partial<CommandItem> = {}): CommandItem => ({
  id: `action:${label}`,
  label,
  group: 'Actions',
  onSelect: () => {},
  ...extra,
});

const ITEMS = [
  page('Model Catalog'),
  page('Model Evaluations'),
  page('Jobs', { description: 'Workspace' }),
  page('Datasets'),
  action('Create Dataset', { keywords: ['upload'] }),
];

const labels = (query: string) =>
  filterAndGroupCommands(ITEMS, query).map(({ heading, items }) => [
    heading,
    items.map((item) => item.label),
  ]);

describe('scoreCommand', () => {
  it('ranks exact, prefix, word-prefix, substring, secondary and subsequence matches in that order', () => {
    const item = page('Model Catalog', { description: 'Models', keywords: ['nim'] });
    const scores = ['model catalog', 'model', 'cat', 'atalo', 'nim', 'mdlcat'].map((query) =>
      scoreCommand(item, query)
    );

    expect(scores).toEqual([...scores].sort((a, b) => b - a));
    expect(new Set(scores).size).toBe(scores.length);
    expect(scoreCommand(item, 'zebra')).toBe(0);
  });

  it('ignores case, accents and surrounding space', () => {
    expect(scoreCommand(page('Résumé Parser'), '  RESUME ')).toBeGreaterThan(0);
  });

  it('needs two letters before matching out-of-order fragments', () => {
    expect(scoreCommand(page('Jobs'), 'b')).toBe(40);
    expect(scoreCommand(page('Jobs'), 'js')).toBe(10);
  });
});

describe('filterAndGroupCommands', () => {
  it('returns every item, grouped in input order, for an empty query', () => {
    expect(labels('')).toEqual([
      ['Pages', ['Model Catalog', 'Model Evaluations', 'Jobs', 'Datasets']],
      ['Actions', ['Create Dataset']],
    ]);
  });

  it('ranks within a group and drops groups with no match', () => {
    expect(labels('dataset')).toEqual([
      ['Pages', ['Datasets']],
      ['Actions', ['Create Dataset']],
    ]);
    expect(labels('eval')).toEqual([['Pages', ['Model Evaluations']]]);
  });

  it('matches descriptions and keywords', () => {
    expect(labels('workspace')).toEqual([['Pages', ['Jobs']]]);
    expect(labels('upload')).toEqual([['Actions', ['Create Dataset']]]);
  });

  it('returns no groups when nothing matches', () => {
    expect(filterAndGroupCommands(ITEMS, 'zebra')).toEqual([]);
  });
});
