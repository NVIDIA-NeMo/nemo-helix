// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import {
  useCommandRegistryActions,
  useRegisterCommands,
} from '@studio/components/CommandPalette/hooks';
import { useRecents } from '@studio/components/CommandPalette/recents';
import type { StudioCommand } from '@studio/components/CommandPalette/types';
import { useWorkspaceFromPathIfExists } from '@studio/hooks/useWorkspaceFromPath';
import { useEffect, useMemo, useRef } from 'react';
import { useLocation } from 'react-router';

/** A page action for the palette. Handlers may change every render; only the flags re-register. */
export interface PageAction {
  id: string;
  title: string;
  keywords?: readonly string[];
  /** Leave the action out while the page cannot run it, the same rule as its button. */
  enabled?: boolean;
  shortcut?: StudioCommand['shortcut'];
  perform: () => void;
}

/**
 * Register a page's actions under "Current page". Pages rarely memoize their handlers, so this
 * keeps the latest ones in a ref and re-registers only when what is shown changes.
 */
export const usePageCommands = (actions: readonly PageAction[]) => {
  const latest = useRef(actions);
  latest.current = actions;

  const signature = actions
    .filter((action) => action.enabled !== false)
    .map((action) =>
      [
        action.id,
        action.title,
        action.keywords?.join(' ') ?? '',
        action.shortcut?.join(' ') ?? '',
      ].join('\u0000')
    )
    .join('\u0001');

  const commands = useMemo<StudioCommand[]>(
    () =>
      latest.current
        .filter((action) => action.enabled !== false)
        .map((action) => ({
          id: `page.${action.id}`,
          title: action.title,
          section: 'Current page',
          keywords: action.keywords,
          shortcut: action.shortcut,
          perform: () => {
            // The palette can still list a command for a moment after the page disables it.
            const current = latest.current.find((a) => a.id === action.id);
            if (current && current.enabled !== false) {
              current.perform();
            }
          },
        })),
    // `signature` captures everything the registered commands show.
    // eslint-disable-next-line react-hooks/exhaustive-deps
    [signature]
  );

  useRegisterCommands(commands);
};

/** Remember the current page under Recent so the palette can reopen it. */
export const useRecordRecentVisit = (title: string | undefined) => {
  const actions = useCommandRegistryActions();
  const workspace = useWorkspaceFromPathIfExists();
  const { pathname } = useLocation();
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
