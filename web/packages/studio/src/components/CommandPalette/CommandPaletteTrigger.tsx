// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { MagnifyingGlass } from '@nemo/icons/icons';
import { Button, Tooltip } from '@nvidia/foundations-react-core';
import {
  useCommandRegistryActions,
  useCommandRegistryState,
} from '@studio/components/CommandPalette/hooks';
import { ShortcutKeys } from '@studio/components/CommandPalette/ShortcutKeys';
import {
  ariaKeyShortcut,
  isShortcutActive,
  OPEN_PALETTE_COMMAND_ID,
  OPEN_PALETTE_SHORTCUT,
} from '@studio/components/CommandPalette/shortcuts';
import type { FC } from 'react';

export const CommandPaletteTrigger: FC = () => {
  const actions = useCommandRegistryActions();
  const { isMac, commands, singleKeyShortcutsEnabled } = useCommandRegistryState();
  // Follow a user remap; fall back to the default before the command registers.
  const opener = commands.find((command) => command.id === OPEN_PALETTE_COMMAND_ID);
  const assigned = opener ? opener.shortcut : OPEN_PALETTE_SHORTCUT;
  // Don't advertise a remapped plain key while single-key shortcuts are off.
  const shortcut =
    assigned && isShortcutActive(assigned, singleKeyShortcutsEnabled) ? assigned : undefined;

  return (
    <Tooltip slotContent="Search or jump to anything" side="bottom">
      <Button
        kind="secondary"
        color="neutral"
        size="small"
        aria-label="Search or jump to anything"
        aria-keyshortcuts={shortcut ? ariaKeyShortcut(shortcut, isMac) : undefined}
        onClick={() => actions?.setPaletteOpen(true)}
      >
        <MagnifyingGlass />
        <span className="hidden md:inline">Search</span>
        {shortcut ? <ShortcutKeys shortcut={shortcut} isMac={isMac} /> : null}
      </Button>
    </Tooltip>
  );
};
