// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { CommandPalette } from '@studio/components/CommandPalette/CommandPalette';
import { CommandRegistry } from '@studio/components/CommandPalette/CommandRegistry';
import { CoreCommands } from '@studio/components/CommandPalette/CoreCommands';
import { ShortcutsHelpModal } from '@studio/components/CommandPalette/ShortcutsHelpModal';
import type { FC, ReactNode } from 'react';

interface Props {
  children: ReactNode;
  /** Offer the workspace's pages. False while the side nav is hidden. */
  workspaceNav?: boolean;
}

/** Must sit inside the router and the plugin provider. */
export const CommandPaletteRoot: FC<Props> = ({ children, workspaceNav = true }) => (
  <CommandRegistry>
    {children}
    <CoreCommands workspaceNav={workspaceNav} />
    <CommandPalette workspaceNav={workspaceNav} />
    <ShortcutsHelpModal />
  </CommandRegistry>
);
