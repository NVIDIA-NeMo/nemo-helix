// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { ENTITY_ICONS } from '@nemo/common/src/constants/entityIcons';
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
import {
  getAgentSideNavItems,
  getAnonymizerSideNavItems,
  getBaseModelsSideNavItems,
  getCustomizationSideNavItems,
  getDashboardSideNavItems,
  getDataDesignerSideNavItems,
  getDeploymentSideNavItems,
  getEvaluationSideNavItems,
  getExperimentSideNavItems,
  getFilesetSideNavItems,
  getGuardrailsSideNavItems,
  getInferenceProviderSideNavItems,
  getJobSideNavItems,
  getModelCompareSideNavItems,
  getSafeSynthesizerSideNavItems,
  getSettingsSideNavItems,
  getTasksetSideNavItems,
  getVirtualModelsSideNavItems,
} from '@studio/routes/groups';
import { getAgentsListRoute, getWorkspaceDatasetsRoute } from '@studio/routes/utils';
import { useMemo } from 'react';
import { generatePath } from 'react-router';

// These rows stand for the entity their landing page lists, so they take
// that entity's canonical glyph.
const AgentsIcon = ENTITY_ICONS.agents;
const DatasetsIcon = ENTITY_ICONS.datasets;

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

  const items = useMemo<NavInputItem[]>(() => {
    const agentsRow = showAgents
      ? [
          {
            id: 'agents',
            slotIcon: <AgentsIcon className={iconColorClass} />,
            slotLabel: 'Agents',
            href: getAgentsListRoute(workspace),
          },
        ]
      : [];

    const sections: { group?: string; items: NavItemData[] }[] = [
      {
        items: [...getDashboardSideNavItems(workspace), ...getModelCompareSideNavItems(workspace)],
      },
      {
        group: 'Agent Development',
        items: [
          ...agentsRow,
          ...(showAgents ? getAgentSideNavItems(workspace) : []),
          ...getExperimentSideNavItems(workspace),
          ...getTasksetSideNavItems(workspace),
        ],
      },
      {
        group: 'Models',
        items: [
          ...getBaseModelsSideNavItems(workspace),
          ...getEvaluationSideNavItems(workspace),
          ...getCustomizationSideNavItems(workspace),
          ...getDeploymentSideNavItems(workspace),
          ...getVirtualModelsSideNavItems(workspace),
        ],
      },
      {
        group: 'Resources',
        items: [
          {
            id: 'dataset-list',
            slotIcon: <DatasetsIcon className={iconColorClass} />,
            slotLabel: 'Datasets',
            href: getWorkspaceDatasetsRoute(workspace),
          },
        ],
      },
      { group: 'Safety', items: getGuardrailsSideNavItems(workspace) },
      {
        group: 'Data Preparation',
        items: [
          ...getDataDesignerSideNavItems(workspace),
          ...getSafeSynthesizerSideNavItems(workspace),
          ...getAnonymizerSideNavItems(workspace),
        ],
      },
      {
        group: 'Workspace',
        items: [
          ...getInferenceProviderSideNavItems(workspace),
          ...getFilesetSideNavItems(workspace),
          ...getJobSideNavItems(workspace),
          ...getSettingsSideNavItems(workspace),
        ],
      },
    ];

    // Empty sections are kept so plugin groups can merge into them (e.g. Safety);
    // the drawer drops any group that is still empty. The first section is heading-less.
    return sections.map((s) =>
      s.group === undefined ? { items: s.items } : { group: s.group, items: s.items }
    );
  }, [workspace, showAgents]);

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
