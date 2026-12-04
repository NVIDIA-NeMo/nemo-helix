// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { findNavHref } from '@studio/components/CommandPalette/navCommands';
import type { NavInputItem } from '@studio/components/Layouts/NavigationDrawer/types';

export interface GoToShortcut {
  /** Pressed after `g`, lowercase. */
  readonly key: string;
  /** The side-nav row whose page it opens. */
  readonly navId: string;
  readonly label: string;
}

/**
 * `g` then a letter, for the pages people move between most. A shortcut whose page the side nav
 * hides (flag off, plugin missing) is dropped by {@link resolveGoToTargets}.
 */
export const GO_TO_SHORTCUTS: readonly GoToShortcut[] = [
  { key: 'h', navId: 'dashboard', label: 'Go to Dashboard' },
  { key: 'a', navId: 'agents', label: 'Go to Agents' },
  { key: 'm', navId: 'base-models', label: 'Go to Model Catalog' },
  { key: 'e', navId: 'evaluation-results', label: 'Go to Model Evaluations' },
  { key: 'd', navId: 'dataset-list', label: 'Go to Datasets' },
  { key: 'j', navId: 'jobs', label: 'Go to Jobs' },
  { key: 's', navId: 'settings', label: 'Go to Settings' },
];

/** Second key to destination, for the go-to shortcuts whose page this workspace's nav shows. */
export const resolveGoToTargets = (navItems: NavInputItem[]): Map<string, string> =>
  new Map(
    GO_TO_SHORTCUTS.flatMap(({ key, navId }) => {
      const href = findNavHref(navItems, navId);
      return href ? [[key, href] as const] : [];
    })
  );
