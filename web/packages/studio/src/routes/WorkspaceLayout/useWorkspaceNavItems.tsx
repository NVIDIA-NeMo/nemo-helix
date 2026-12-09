// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { logger } from '@nemo/common/src/utils/logger';
import type {
  NavInputItem,
  NavItem as NavItemData,
} from '@studio/components/Layouts/NavigationDrawer/types';
import { isGroup } from '@studio/components/Layouts/NavigationDrawer/utils';
import { ROUTES } from '@studio/constants/routes';
import { LazyPluginNavIcon } from '@studio/plugins/LazyPluginNavIcon';
import {
  usePluginInstalled,
  usePluginLoadFailures,
  usePlugins,
  usePluginsError,
  usePluginsLoaded,
} from '@studio/plugins/PluginContext';
import { iconColorClass } from '@studio/routes/constants';
import { getWorkspaceNavSections } from '@studio/routes/WorkspaceLayout/workspaceNavSections';
import { useMemo } from 'react';
import { generatePath } from 'react-router';

/**
 * The workspace's full navigation: core sections with plugin groups merged in. The side nav renders
 * it and the command palette turns it into "Go to" commands, so the two can never disagree.
 */
export const useWorkspaceNavItems = (workspace: string): NavInputItem[] => {
  const plugins = usePlugins();
  const failedPlugins = usePluginLoadFailures();
  const agentsInstalled = usePluginInstalled('agents');
  const pluginsLoaded = usePluginsLoaded();
  const pluginsError = usePluginsError();
  const manifestResolved = pluginsLoaded && !pluginsError;
  const showAgents = agentsInstalled || !manifestResolved;

  const items = useMemo(
    () => getWorkspaceNavSections(workspace, showAgents),
    [workspace, showAgents]
  );

  const pluginNavGroups = useMemo(
    () => [
      ...plugins.flatMap((plugin) => {
        try {
          return plugin.navItems(workspace).map((group) => ({
            group: group.group,
            items: group.items.map((item) => ({
              // Namespaced: ids are React keys and accordion-state keys, and
              // merging puts plugin items in the same array as core ones.
              id: `${plugin.name}:${item.id}`,
              slotIcon: <LazyPluginNavIcon iconName={item.iconName} className={iconColorClass} />,
              slotLabel: item.label,
              href: item.href,
            })),
          }));
        } catch (err) {
          logger.warn(`[plugins] navItems() threw for plugin "${plugin.name}":`, err);
          return [];
        }
      }),
      ...(failedPlugins.length
        ? [
            {
              group: 'FAILED PLUGINS',
              items: failedPlugins.map(({ name, issues }) => ({
                id: `failed:${name}`,
                slotIcon: <LazyPluginNavIcon iconName="warning" className={iconColorClass} />,
                slotLabel: `${name} [${issues[0].code}]`,
                href: generatePath(ROUTES.workspace.plugin, { workspace, pluginName: name }),
              })),
            },
          ]
        : []),
    ],
    [plugins, failedPlugins, workspace]
  );

  // A plugin naming an existing group joins it rather than rendering a second
  // header with the same label. Unmatched groups append in plugin order.
  const allItems = useMemo<NavInputItem[]>(() => {
    const pending = new Map<string, NavItemData[]>();
    for (const { group, items: groupItems } of pluginNavGroups) {
      pending.set(group, [...(pending.get(group) ?? []), ...groupItems]);
    }

    const merged: NavInputItem[] = items.map((entry) => {
      if (!isGroup(entry) || entry.group === undefined) {
        return entry;
      }
      const extra = pending.get(entry.group);
      if (!extra) {
        return entry;
      }
      pending.delete(entry.group);
      return { ...entry, items: [...entry.items, ...extra] };
    });

    for (const [group, groupItems] of pending) {
      merged.push({ group, items: groupItems });
    }
    return merged;
  }, [items, pluginNavGroups]);

  return allItems;
};
