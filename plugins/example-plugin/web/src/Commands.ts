// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { pluginPath } from './paths';
import type { PluginCommand } from './types';

/**
 * Optional: entries for Studio's command palette (Cmd/Ctrl+K). Each is a destination; Studio
 * navigates to `href` when the user picks it. Studio gives them no default shortcut, and users
 * can bind one from the shortcuts sheet.
 */
export const commands = (workspaceId: string): PluginCommand[] => [
  {
    id: 'open-shared-ui',
    label: 'Open the example plugin\'s shared UI demo',
    keywords: ['example', 'demo', 'components'],
    href: pluginPath(workspaceId, 'shared-ui'),
  },
];
