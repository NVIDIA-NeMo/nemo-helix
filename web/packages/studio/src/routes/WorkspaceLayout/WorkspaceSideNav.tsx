// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { NavigationDrawer } from '@studio/components/Layouts/NavigationDrawer';
import { useWorkspaceFromPath } from '@studio/hooks/useWorkspaceFromPath';
import { useWorkspaceNavItems } from '@studio/routes/WorkspaceLayout/useWorkspaceNavItems';

export const WorkspaceSideNav = ({ collapsed }: { collapsed?: boolean }) => {
  const workspace = useWorkspaceFromPath();
  const items = useWorkspaceNavItems(workspace);

  return <NavigationDrawer items={items} collapsed={collapsed} />;
};
