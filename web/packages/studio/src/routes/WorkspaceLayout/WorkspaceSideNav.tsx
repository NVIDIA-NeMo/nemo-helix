// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { logger } from '@nemo/common/src/utils/logger';
import { NavigationDrawer } from '@studio/components/Layouts/NavigationDrawer';
import type {
  NavInputItem,
  NavItem as NavItemData,
} from '@studio/components/Layouts/NavigationDrawer/types';
import { collectNavPrefetchers, isGroup } from '@studio/components/Layouts/NavigationDrawer/utils';
import { useWorkspaceFromPath } from '@studio/hooks/useWorkspaceFromPath';
import {
  usePluginInstalled,
  usePlugins,
  usePluginsError,
  usePluginsLoaded,
} from '@studio/plugins/PluginContext';
import { iconColorClass } from '@studio/routes/constants';
import { useIdleRoutePrefetch } from '@studio/routes/useIdleRoutePrefetch';
import { getWorkspaceNavSections } from '@studio/routes/WorkspaceLayout/workspaceNavSections';
import { lazy, Suspense, useMemo } from 'react';

const NoPluginNavIcon = () => null;

// Without the catch, a failed chunk (e.g. after a redeploy) reaches the root errorElement.
const PluginNavIcon = lazy(() =>
  import('@studio/plugins/PluginNavIcon')
    .then((m) => ({ default: m.PluginNavIcon }))
    .catch((err: unknown) => {
      logger.warn('[plugins] Failed to load plugin nav icons:', err);
      return { default: NoPluginNavIcon };
    })
);

export const WorkspaceSideNav = ({ collapsed }: { collapsed?: boolean }) => {
  const workspace = useWorkspaceFromPath();
  const plugins = usePlugins();
  const agentsInstalled = usePluginInstalled('agents');
  const pluginsLoaded = usePluginsLoaded();
  const pluginsError = usePluginsError();
  const manifestResolved = pluginsLoaded && !pluginsError;
  const showAgents = agentsInstalled || !manifestResolved;

  const items = useMemo(
    () => getWorkspaceNavSections(workspace, showAgents),
    [workspace, showAgents]
  );
  // Plugin rows are left out: their pages load through the plugin runtime, not the route tree.
  const prefetches = useMemo(() => collectNavPrefetchers(items), [items]);
  useIdleRoutePrefetch(prefetches);

  const pluginNavGroups = useMemo(
    () =>
      plugins.flatMap((plugin) => {
        try {
          return plugin.navItems(workspace).map((group) => ({
            group: group.group,
            items: group.items.map((item) => ({
              // Namespaced: ids are React keys and accordion-state keys, and
              // merging puts plugin items in the same array as core ones.
              id: `${plugin.name}:${item.id}`,
              slotIcon: (
                <Suspense>
                  <PluginNavIcon iconName={item.iconName} className={iconColorClass} />
                </Suspense>
              ),
              slotLabel: item.label,
              href: item.href,
            })),
          }));
        } catch (err) {
          logger.warn(`[plugins] navItems() threw for plugin "${plugin.name}":`, err);
          return [];
        }
      }),
    [plugins, workspace]
  );

  // A plugin naming an existing group joins it rather than rendering a second
  // header with the same label. Unmatched groups append in plugin order.
  const allItems = useMemo<NavInputItem[]>(() => {
    const pending = new Map<string, NavItemData[]>();
    for (const { group, items: groupItems } of pluginNavGroups) {
      pending.set(group, [...(pending.get(group) ?? []), ...groupItems]);
    }

    const merged: NavInputItem[] = items.map((entry) => {
      if (!isGroup(entry) || entry.group === undefined) return entry;
      const extra = pending.get(entry.group);
      if (!extra) return entry;
      pending.delete(entry.group);
      return { ...entry, items: [...entry.items, ...extra] };
    });

    for (const [group, groupItems] of pending) {
      merged.push({ group, items: groupItems });
    }
    return merged;
  }, [items, pluginNavGroups]);

  return <NavigationDrawer items={allItems} collapsed={collapsed} />;
};
