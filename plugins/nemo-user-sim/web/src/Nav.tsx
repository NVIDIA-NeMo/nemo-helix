// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { getRunListRoute } from './paths';
import type { PluginNavGroup } from './types';

/** Studio merges plugin groups by name. 'Agent Development' is a built-in section, so the item joins it next to Experiments. */
export const navItems = (workspaceId: string): PluginNavGroup[] => [
  {
    group: 'Agent Development',
    items: [
      {
        id: 'user-sim-runs',
        iconName: 'users',
        label: 'User Simulation',
        href: getRunListRoute(workspaceId),
      },
    ],
  },
];
