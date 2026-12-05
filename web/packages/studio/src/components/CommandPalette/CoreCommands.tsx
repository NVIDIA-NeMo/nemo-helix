// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { logger } from '@nemo/common/src/utils/logger';
import { useEntitiesListWorkspaces } from '@nemo/sdk/generated/platform/entity-store';
import {
  useCommandRegistryActions,
  useRegisterCommands,
} from '@studio/components/CommandPalette/hooks';
import {
  GO_TO_SHORTCUTS,
  OPEN_PALETTE_COMMAND_ID,
  OPEN_PALETTE_SHORTCUT,
  SHOW_SHORTCUTS_COMMAND_ID,
  SHOW_SHORTCUTS_SHORTCUT,
} from '@studio/components/CommandPalette/shortcuts';
import type { StudioCommand } from '@studio/components/CommandPalette/types';
import type { NavInputItem, NavItem } from '@studio/components/Layouts/NavigationDrawer/types';
import { isGroup } from '@studio/components/Layouts/NavigationDrawer/utils';
import { useRecentWorkspaces } from '@studio/components/WorkspaceDropdown/useRecentWorkspaces';
import { DEFAULT_LARGE_PAGE_SIZE } from '@studio/constants/constants';
import { LINK_DOCS_STUDIO } from '@studio/constants/links';
import { useWorkspaceFromPathIfExists } from '@studio/hooks/useWorkspaceFromPath';
import { usePlugins } from '@studio/plugins/PluginContext';
import { getWorkspaceDetailsDefaultRoute } from '@studio/routes/utils';
import { useWorkspaceNavItems } from '@studio/routes/WorkspaceLayout/useWorkspaceNavItems';
import { useMemo, type FC } from 'react';
import { useNavigate } from 'react-router';

interface NavTarget {
  id: string;
  label: string;
  group?: string;
  icon?: NavItem['slotIcon'];
  href: string;
}

/** Every linkable nav row, parents and children alike, with the group it sits under. */
const flattenNav = (items: NavInputItem[]): NavTarget[] =>
  items.flatMap((entry) => {
    const group = isGroup(entry) ? entry.group : undefined;
    const rows = isGroup(entry) ? entry.items : [entry];
    return rows.flatMap((row) =>
      [row, ...(row.subItems ?? [])].flatMap((item) =>
        item.href !== undefined && typeof item.slotLabel === 'string'
          ? [{ id: item.id, label: item.slotLabel, group, icon: item.slotIcon, href: item.href }]
          : []
      )
    );
  });

/** "Go to" commands for the workspace's nav, so the palette always matches the sidebar. */
const WorkspaceNavCommands: FC<{ workspace: string }> = ({ workspace }) => {
  const navigate = useNavigate();
  const navItems = useWorkspaceNavItems(workspace);

  const commands = useMemo<StudioCommand[]>(
    () =>
      flattenNav(navItems).map((target) => ({
        id: `nav.${target.id}`,
        title: target.label,
        section: 'Navigation',
        keywords: target.group ? [target.group] : undefined,
        icon: target.icon,
        shortcut: GO_TO_SHORTCUTS[target.id],
        path: target.href,
        perform: () => navigate(target.href),
      })),
    [navItems, navigate]
  );

  useRegisterCommands(commands);
  return null;
};

/**
 * "Switch to" commands for recent workspaces. History alone is not enough: it can hold a workspace
 * that was deleted or is no longer accessible, so only names the API still lists are offered, as
 * in the workspace dropdown (whose query this shares).
 */
const WorkspaceSwitchCommands: FC<{ workspace: string | undefined }> = ({ workspace }) => {
  const navigate = useNavigate();
  const { recentWorkspaces } = useRecentWorkspaces();
  const { data } = useEntitiesListWorkspaces(
    { page: 1, page_size: DEFAULT_LARGE_PAGE_SIZE },
    { query: { enabled: recentWorkspaces.length > 0, staleTime: 5_000 } }
  );

  const commands = useMemo<StudioCommand[]>(() => {
    const available = new Set(data?.data?.map((w) => w.name));
    return recentWorkspaces
      .filter((name) => name !== workspace && available.has(name))
      .map((name) => ({
        id: `workspace.${name}`,
        title: `Switch to ${name}`,
        section: 'Workspaces',
        keywords: ['workspace', 'change'],
        path: getWorkspaceDetailsDefaultRoute(name),
        perform: () => navigate(getWorkspaceDetailsDefaultRoute(name)),
      }));
  }, [recentWorkspaces, data, workspace, navigate]);

  useRegisterCommands(commands);
  return null;
};

/**
 * Commands plugins declare through their optional `commands` export. They land in Actions with
 * no default shortcut, so a plugin cannot take a key; users can bind one from the shortcuts sheet.
 */
const PluginCommands: FC<{ workspace: string }> = ({ workspace }) => {
  const navigate = useNavigate();
  const plugins = usePlugins();

  const commands = useMemo<StudioCommand[]>(
    () =>
      plugins.flatMap((plugin) => {
        if (!plugin.commands) return [];
        try {
          return plugin.commands(workspace).map((command) => ({
            id: `plugin.${plugin.name}.${command.id}`,
            title: command.label,
            section: 'Actions' as const,
            keywords: [...(command.keywords ?? []), plugin.name],
            path: command.href,
            perform: () => navigate(command.href),
          }));
        } catch (err) {
          logger.warn(`[plugins] commands() threw for plugin "${plugin.name}":`, err);
          return [];
        }
      }),
    [plugins, workspace, navigate]
  );

  useRegisterCommands(commands);
  return null;
};

const HelpCommands: FC = () => {
  const actions = useCommandRegistryActions();

  const commands = useMemo<StudioCommand[]>(
    () => [
      {
        id: OPEN_PALETTE_COMMAND_ID,
        title: 'Open command palette',
        section: 'Help',
        shortcut: OPEN_PALETTE_SHORTCUT,
        global: true,
        // Choosing it from the palette would close the palette and then reopen it.
        hidden: true,
        perform: () => actions?.setPaletteOpen((open) => !open),
      },
      {
        id: SHOW_SHORTCUTS_COMMAND_ID,
        title: 'Keyboard shortcuts',
        section: 'Help',
        keywords: ['hotkeys', 'keys', 'help'],
        shortcut: SHOW_SHORTCUTS_SHORTCUT,
        perform: () => actions?.setHelpOpen(true),
      },
      {
        id: 'help.docs',
        title: 'Open documentation',
        section: 'Help',
        keywords: ['docs', 'help', 'guide'],
        perform: () => window.open(LINK_DOCS_STUDIO, '_blank', 'noopener,noreferrer'),
      },
    ],
    [actions]
  );

  useRegisterCommands(commands);
  return null;
};

/**
 * Commands that exist on every page. Page-level components add their own with
 * `useRegisterCommands` (the sidebar toggle and theme switch do this).
 */
export const CoreCommands: FC<{ workspaceNav: boolean }> = ({ workspaceNav }) => {
  const workspace = useWorkspaceFromPathIfExists();
  return (
    <>
      <HelpCommands />
      <WorkspaceSwitchCommands workspace={workspace} />
      {/* Plugin commands are workspace pages too, so they follow the side nav's visibility. */}
      {workspace && workspaceNav && (
        <>
          <WorkspaceNavCommands key={workspace} workspace={workspace} />
          <PluginCommands key={`plugins-${workspace}`} workspace={workspace} />
        </>
      )}
    </>
  );
};
