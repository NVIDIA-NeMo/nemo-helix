// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { buildActionCommands } from '@studio/components/CommandPalette/actionCommands';
import { CommandPalette } from '@studio/components/CommandPalette/CommandPalette';
import {
  CommandPaletteContext,
  type CommandPaletteContextValue,
} from '@studio/components/CommandPalette/CommandPaletteContext';
import { filterAndGroupCommands } from '@studio/components/CommandPalette/filterCommands';
import { collectNavIds, navItemsToCommands } from '@studio/components/CommandPalette/navCommands';
import type { CommandItem } from '@studio/components/CommandPalette/types';
import { useEntitySearchCommands } from '@studio/components/CommandPalette/useEntitySearchCommands';
import { KeyboardShortcutsModal } from '@studio/components/KeyboardShortcuts/KeyboardShortcutsModal';
import { resolveGoToTargets } from '@studio/components/KeyboardShortcuts/shortcuts';
import { useGlobalShortcuts } from '@studio/hooks/useGlobalShortcuts';
import { useWorkspaceNavItems } from '@studio/routes/WorkspaceLayout/useWorkspaceNavItems';
import { type FC, lazy, type ReactNode, Suspense, useCallback, useMemo, useState } from 'react';
import { useNavigate } from 'react-router';

// Lazy: the dataset form only loads once someone picks "Create Dataset".
const NewDatasetPanel = lazy(() =>
  import('@studio/components/NewDatasetButton/NewDatasetPanel').then((m) => ({
    default: m.NewDatasetPanel,
  }))
);

export interface CommandPaletteProviderProps {
  workspace: string;
  /** Turns the palette and its shortcuts off without unmounting the page, e.g. while it loads. */
  disabled?: boolean;
  children: ReactNode;
}

/**
 * Hosts the workspace command palette and keyboard shortcuts: owns the palette's open state and
 * query, listens for ⌘K / Ctrl+K, `?` and the `g` go-to sequences,
 * builds the page and action commands from the side-nav config, adds name matches from the
 * workspace's entity lists, and runs whatever is picked.
 */
export const CommandPaletteProvider: FC<CommandPaletteProviderProps> = ({
  workspace,
  disabled = false,
  children,
}) => {
  const navigate = useNavigate();
  const [isOpen, setIsOpen] = useState(false);
  const [openCount, setOpenCount] = useState(0);
  const [query, setQuery] = useState('');
  const [isNewDatasetOpen, setNewDatasetOpen] = useState(false);
  const openNewDataset = useCallback(() => setNewDatasetOpen(true), []);
  const closeNewDataset = useCallback(() => setNewDatasetOpen(false), []);
  const [isShortcutsOpen, setShortcutsOpen] = useState(false);
  const openShortcuts = useCallback(() => setShortcutsOpen(true), []);
  const closeShortcuts = useCallback(() => setShortcutsOpen(false), []);

  const navItems = useWorkspaceNavItems(workspace);
  const goToTargets = useMemo(() => resolveGoToTargets(navItems), [navItems]);
  const entitySearch = useEntitySearchCommands(workspace, query, isOpen && !disabled);
  const commands = useMemo<CommandItem[]>(
    () => [
      ...navItemsToCommands(navItems),
      ...buildActionCommands(workspace, collectNavIds(navItems), {
        onCreateDataset: openNewDataset,
        onShowShortcuts: openShortcuts,
      }),
      ...entitySearch.commands,
    ],
    [navItems, workspace, openNewDataset, openShortcuts, entitySearch.commands]
  );
  const groups = useMemo(() => filterAndGroupCommands(commands, query), [commands, query]);

  const openPalette = useCallback(() => {
    setQuery('');
    // A new key remounts the palette, so each opening starts on the first result.
    setOpenCount((count) => count + 1);
    setIsOpen(true);
  }, []);

  const togglePalette = useCallback(() => {
    if (isOpen) {
      setIsOpen(false);
    } else {
      openPalette();
    }
  }, [isOpen, openPalette]);

  const goTo = useCallback((href: string) => navigate(href), [navigate]);
  useGlobalShortcuts({
    enabled: !disabled,
    onTogglePalette: togglePalette,
    onShowShortcuts: openShortcuts,
    goToTargets,
    onGoTo: goTo,
  });

  const handleActivate = useCallback(
    (item: CommandItem) => {
      if (item.onSelect) {
        item.onSelect();
      } else if (item.href) {
        navigate(item.href);
      }
    },
    [navigate]
  );

  const contextValue = useMemo<CommandPaletteContextValue | null>(
    () => (disabled ? null : { openPalette }),
    [disabled, openPalette]
  );

  return (
    <CommandPaletteContext.Provider value={contextValue}>
      {children}
      {!disabled && (
        <CommandPalette
          key={openCount}
          open={isOpen}
          onOpenChange={setIsOpen}
          query={query}
          onQueryChange={setQuery}
          groups={groups}
          isSearching={entitySearch.isSearching}
          onActivate={handleActivate}
        />
      )}
      {isNewDatasetOpen && (
        <Suspense>
          <NewDatasetPanel open onClose={closeNewDataset} />
        </Suspense>
      )}
      {!disabled && (
        <KeyboardShortcutsModal
          open={isShortcutsOpen}
          onClose={closeShortcuts}
          goToTargets={goToTargets}
        />
      )}
    </CommandPaletteContext.Provider>
  );
};
