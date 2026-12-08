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
  OPEN_PALETTE_SHORTCUT,
} from '@studio/components/CommandPalette/shortcuts';
import type { FC } from 'react';

export const CommandPaletteTrigger: FC = () => {
  const actions = useCommandRegistryActions();
  const { isMac } = useCommandRegistryState();

  return (
    <Tooltip slotContent="Search or jump to anything" side="bottom">
      <Button
        kind="secondary"
        color="neutral"
        size="small"
        aria-label="Search or jump to anything"
        aria-keyshortcuts={ariaKeyShortcut(OPEN_PALETTE_SHORTCUT, isMac)}
        onClick={() => actions?.setPaletteOpen(true)}
      >
        <MagnifyingGlass />
        <span className="hidden md:inline">Search</span>
        <ShortcutKeys shortcut={OPEN_PALETTE_SHORTCUT} isMac={isMac} />
      </Button>
    </Tooltip>
  );
};
