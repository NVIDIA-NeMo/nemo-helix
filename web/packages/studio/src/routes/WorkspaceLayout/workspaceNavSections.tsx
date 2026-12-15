// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { ENTITY_ICONS } from '@nemo/common/src/constants/entityIcons';
import type {
  NavInputItem,
  NavItem as NavItemData,
} from '@studio/components/Layouts/NavigationDrawer/types';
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
  preloadAgentsListPage,
  preloadDatasetListPage,
} from '@studio/routes/groups';
import { getAgentsListRoute, getWorkspaceDatasetsRoute } from '@studio/routes/utils';

// These rows stand for the entity their landing page lists, so they take
// that entity's canonical glyph.
const AgentsIcon = ENTITY_ICONS.agents;
const DatasetsIcon = ENTITY_ICONS.datasets;

/**
 * Studio's own side-nav sections, in drawer order. Each route group offers a row only while its
 * route is registered, and the row's `prefetch` loads that route's own lazy page.
 */
export const getWorkspaceNavSections = (workspace: string, showAgents: boolean): NavInputItem[] => {
  const agentsRow = showAgents
    ? [
        {
          id: 'agents',
          slotIcon: <AgentsIcon className={iconColorClass} />,
          slotLabel: 'Agents',
          href: getAgentsListRoute(workspace),
          prefetch: preloadAgentsListPage,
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
          prefetch: preloadDatasetListPage,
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
};
