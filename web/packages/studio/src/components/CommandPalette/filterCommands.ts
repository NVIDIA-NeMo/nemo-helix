// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import type { CommandGroup, CommandItem } from '@studio/components/CommandPalette/types';

/** Case- and accent-insensitive form of `value`, for matching. */
const fold = (value: string): string =>
  value
    .normalize('NFD')
    .replace(/[\u0300-\u036f]/g, '')
    .toLowerCase();

const isSubsequence = (needle: string, haystack: string): boolean => {
  let matched = 0;
  for (const char of haystack) {
    if (char === needle[matched]) matched += 1;
    if (matched === needle.length) return true;
  }
  return false;
};

/**
 * How well `query` matches `item`; 0 means it doesn't. An exact label beats a label prefix, which
 * beats a word prefix, a substring, a description or keyword hit, and finally the query's letters
 * appearing in order ("mdlcat" for "Model Catalog"). An empty query matches everything equally.
 */
export const scoreCommand = (item: CommandItem, query: string): number => {
  const needle = fold(query.trim());
  if (!needle) return 1;
  const label = fold(item.label);
  if (label === needle) return 100;
  if (label.startsWith(needle)) return 80;
  if (label.split(/[\s/_-]+/).some((word) => word.startsWith(needle))) return 60;
  if (label.includes(needle)) return 40;
  const secondary = [item.description ?? '', ...(item.keywords ?? [])].map(fold);
  if (secondary.some((text) => text.includes(needle))) return 20;
  if (needle.length >= 2 && isSubsequence(needle, label)) return 10;
  return 0;
};

/**
 * Drops the items that don't match `query`, ranks the rest within their group, and returns the
 * non-empty groups. Groups keep the order they first appear in `items`, so sections don't jump
 * around while the user types.
 */
export const filterAndGroupCommands = (
  items: readonly CommandItem[],
  query: string
): CommandGroup[] => {
  const groups = new Map<string, { item: CommandItem; score: number; index: number }[]>();
  items.forEach((item, index) => {
    const score = scoreCommand(item, query);
    if (score === 0) return;
    const bucket = groups.get(item.group) ?? [];
    bucket.push({ item, score, index });
    groups.set(item.group, bucket);
  });
  return [...groups].map(([heading, scored]) => ({
    heading,
    items: scored.sort((a, b) => b.score - a.score || a.index - b.index).map(({ item }) => item),
  }));
};
