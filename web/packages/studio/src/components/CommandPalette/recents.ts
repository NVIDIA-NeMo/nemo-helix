// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { useCommandRegistryActions } from '@studio/components/CommandPalette/hooks';
import { useWorkspaceFromPathIfExists } from '@studio/hooks/useWorkspaceFromPath';
import { useLocalStorage } from '@studio/util/hooks/useLocalStorage';
import { COMMAND_PALETTE_RECENTS_KEY_PREFIX } from '@studio/util/localStorage';
import { useCallback, useEffect, useMemo, useRef } from 'react';
import { useLocation } from 'react-router';

export const MAX_RECENTS = 4;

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

/**
 * Newest first, one entry per id or path, capped at {@link MAX_RECENTS}. Matching paths too stops
 * a picked search result and the visit to its page from showing as two rows.
 */
export const pushRecent = (recents: readonly RecentEntry[], entry: RecentEntry): RecentEntry[] =>
  [
    entry,
    ...recents.filter((r) => r.id !== entry.id && (!entry.path || r.path !== entry.path)),
  ].slice(0, MAX_RECENTS);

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

/** Remember the current page under Recent so the palette can reopen it. */
export const useRecordRecentVisit = (title: string | undefined, path?: string) => {
  const actions = useCommandRegistryActions();
  const workspace = useWorkspaceFromPathIfExists();
  const location = useLocation();
  const pathname = path ?? location.pathname;
  const { addRecent } = useRecents(workspace);
  const addRecentRef = useRef(addRecent);
  addRecentRef.current = addRecent;

  useEffect(() => {
    // No provider means the palette is off; nothing would ever read the entry.
    if (!actions || !title) {
      return;
    }
    addRecentRef.current({ id: `page:${pathname}`, title, path: pathname });
  }, [actions, title, pathname]);
};
