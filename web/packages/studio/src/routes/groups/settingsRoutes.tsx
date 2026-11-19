// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { RouteErrorPanel } from '@nemo/common/src/components/ErrorPanel';
import { Cog, Plugin } from '@nemo/icons/icons';
import { ROUTES } from '@studio/constants/routes';
import { iconColorClass } from '@studio/routes/constants';
import { lazyRoute } from '@studio/routes/lazyRoute';
import { getCommunityPluginsRoute, getWorkspaceSettingsRoute } from '@studio/routes/utils';
import type { RouteObject } from 'react-router';

const WorkspaceSettingsRoute = lazyRoute(() =>
  import('@studio/routes/WorkspaceSettingsRoute').then((module) => ({
    default: module.WorkspaceSettingsRoute,
  }))
);

export const settingsRoutes: RouteObject[] = [
  {
    path: ROUTES.workspace.settings,
    element: <WorkspaceSettingsRoute />,
    errorElement: <RouteErrorPanel title="Settings" />,
  },
];

export const getSettingsSideNavItems = (workspace: string) => [
  {
    id: 'settings',
    slotIcon: <Cog className={iconColorClass} />,
    slotLabel: 'Settings',
    href: getWorkspaceSettingsRoute(workspace),
    prefetch: WorkspaceSettingsRoute.preload,
  },
  {
    id: 'community-plugins',
    slotIcon: <Plugin className={iconColorClass} />,
    slotLabel: 'Community Plugins',
    href: getCommunityPluginsRoute(workspace),
  },
];
