// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { NavigationDrawer } from '@studio/components/Layouts/NavigationDrawer';
import { collectNavPrefetchers } from '@studio/components/Layouts/NavigationDrawer/utils';
import { useWorkspaceFromPath } from '@studio/hooks/useWorkspaceFromPath';
import { useIdleRoutePrefetch } from '@studio/routes/useIdleRoutePrefetch';
import { useWorkspaceNavItems } from '@studio/routes/WorkspaceLayout/useWorkspaceNavItems';
import { useMemo } from 'react';

export const WorkspaceSideNav = ({ collapsed }: { collapsed?: boolean }) => {
  const workspace = useWorkspaceFromPath();
  const items = useWorkspaceNavItems(workspace);
  // Plugin rows are left out: their pages load through the plugin runtime, not the route tree.
  const prefetches = useMemo(() => collectNavPrefetchers(items), [items]);
  useIdleRoutePrefetch(prefetches);
  return <NavigationDrawer items={items} collapsed={collapsed} />;
};
