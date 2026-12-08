// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { useLocalStorage } from '@studio/util/hooks/useLocalStorage';
import { COMMAND_PALETTE_RECENTS_KEY_PREFIX } from '@studio/util/localStorage';
import { useCallback, useMemo } from 'react';

export const MAX_RECENTS = 8;

/**
 * A snapshot of something the user ran or visited. Snapshots outlive the command that made them
 * (a search result, a page that is no longer mounted), so they carry enough to reopen the path.
 */
export interface RecentEntry {
  id: string;
  title: string;
  /** Present when the entry can be reopened by navigating, even after its command is gone. */
  path?: string;
}

const isRecentEntry = (value: unknown): value is RecentEntry => {
  if (typeof value !== 'object' || value === null) {
    return false;
  }
  const entry = value as Record<string, unknown>;
  return (
    typeof entry.id === 'string' &&
    typeof entry.title === 'string' &&
    (entry.path === undefined || typeof entry.path === 'string')
  );
};

/** Newest first, one entry per id, capped at {@link MAX_RECENTS}. */
export const pushRecent = (recents: readonly RecentEntry[], entry: RecentEntry): RecentEntry[] =>
  [entry, ...recents.filter((r) => r.id !== entry.id)].slice(0, MAX_RECENTS);

/** Recent palette picks and visited pages, kept per workspace in localStorage. */
export const useRecents = (workspace: string | undefined) => {
  const [stored, setStored] = useLocalStorage<RecentEntry[]>(
    `${COMMAND_PALETTE_RECENTS_KEY_PREFIX}:${workspace ?? ''}`,
    []
  );
  const recents = useMemo(
    () => (Array.isArray(stored) ? stored.filter(isRecentEntry) : []),
    [stored]
  );
  const addRecent = useCallback(
    (entry: RecentEntry) => {
      if (workspace) {
        setStored(pushRecent(recents, entry));
      }
    },
    [workspace, recents, setStored]
  );
  return { recents, addRecent };
};
