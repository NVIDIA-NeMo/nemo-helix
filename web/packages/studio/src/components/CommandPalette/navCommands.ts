// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import type { CommandItem } from '@studio/components/CommandPalette/types';
import type { NavInputItem, NavItem } from '@studio/components/Layouts/NavigationDrawer/types';
import { isGroup } from '@studio/components/Layouts/NavigationDrawer/utils';
import type { ReactNode } from 'react';

export const PAGES_GROUP = 'Pages';

interface SectionedNavItem {
  readonly item: NavItem;
  /** The side-nav group heading, when the item sits under one. */
  readonly section?: string;
}

const withSections = (items: NavInputItem[]): SectionedNavItem[] =>
  items.flatMap((entry) =>
    isGroup(entry) ? entry.items.map((item) => ({ item, section: entry.group })) : [{ item: entry }]
  );

/** Nav labels are `ReactNode`; only plain-text ones can be searched and announced. */
const textOf = (label: ReactNode): string | undefined =>
  typeof label === 'string' ? label : undefined;

/**
 * One "Pages" command per side-nav link, children included, labelled as the nav labels them and
 * described by their section. Links the nav shows twice are listed once, and rows whose label
 * isn't plain text are skipped.
 */
export const navItemsToCommands = (items: NavInputItem[]): CommandItem[] => {
  const seenHrefs = new Set<string>();
  const commands: CommandItem[] = [];
  const add = (command: CommandItem & { href: string }) => {
    if (seenHrefs.has(command.href)) return;
    seenHrefs.add(command.href);
    commands.push(command);
  };

  for (const { item, section } of withSections(items)) {
    const label = textOf(item.slotLabel);
    if (item.href && label) {
      add({
        id: `page:${item.id}`,
        label,
        group: PAGES_GROUP,
        description: section,
        icon: item.slotIcon,
        href: item.href,
      });
    }
    for (const sub of item.subItems ?? []) {
      const subLabel = textOf(sub.slotLabel);
      if (!sub.href || !subLabel) continue;
      add({
        id: `page:${sub.id}`,
        label: subLabel,
        group: PAGES_GROUP,
        description: [section, label].filter(Boolean).join(' / ') || undefined,
        icon: sub.slotIcon,
        href: sub.href,
      });
    }
  }
  return commands;
};

/** Ids of every side-nav row, children included: what this deployment has turned on. */
export const collectNavIds = (items: NavInputItem[]): Set<string> =>
  new Set(
    withSections(items).flatMap(({ item }) => [
      item.id,
      ...(item.subItems ?? []).map((sub) => sub.id),
    ])
  );

/** The link of the side-nav row `id`, if the nav shows it. */
export const findNavHref = (items: NavInputItem[], id: string): string | undefined => {
  for (const { item } of withSections(items)) {
    if (item.id === id) return item.href;
    const sub = item.subItems?.find((candidate) => candidate.id === id);
    if (sub) return sub.href;
  }
  return undefined;
};
