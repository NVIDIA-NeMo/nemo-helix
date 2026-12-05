// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { CommandPalette } from '@studio/components/CommandPalette/CommandPalette';
import { CommandRegistry } from '@studio/components/CommandPalette/CommandRegistry';
import { CoreCommands } from '@studio/components/CommandPalette/CoreCommands';
import { ShortcutsHelpModal } from '@studio/components/CommandPalette/ShortcutsHelpModal';
import type { FC, ReactNode } from 'react';

interface Props {
  children: ReactNode;
  /**
   * Offer the current workspace's pages. Pass false whenever the side nav is hidden (access still
   * being checked, or denied), so the palette never lists what the nav does not.
   */
  workspaceNav?: boolean;
}

/**
 * Mounts the command registry, the global shortcut listener, the palette, and the shortcuts sheet.
 * Must sit inside the router and the plugin provider.
 */
export const CommandPaletteRoot: FC<Props> = ({ children, workspaceNav = true }) => (
  <CommandRegistry>
    {children}
    <CoreCommands workspaceNav={workspaceNav} />
    <CommandPalette />
    <ShortcutsHelpModal />
  </CommandRegistry>
);
