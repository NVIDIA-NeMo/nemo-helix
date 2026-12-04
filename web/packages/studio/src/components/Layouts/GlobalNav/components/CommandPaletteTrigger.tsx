// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { MagnifyingGlass } from '@nemo/icons/icons';
import { Button, Kbd } from '@nvidia/foundations-react-core';
import { useCommandPalette } from '@studio/components/CommandPalette/CommandPaletteContext';
import {
  getCommandPaletteAriaShortcut,
  getShortcutKeyLabels,
  isApplePlatform,
} from '@studio/util/keyboard';
import type { FC } from 'react';

/**
 * App bar button that opens the command palette, showing its shortcut so mouse users learn it.
 * Renders nothing where there is no palette (outside a workspace, or with the flag off).
 */
export const CommandPaletteTrigger: FC = () => {
  const palette = useCommandPalette();
  if (!palette) return null;

  const apple = isApplePlatform();
  const { accelerator } = getShortcutKeyLabels(apple);

  return (
    <Button
      kind="tertiary"
      size="small"
      aria-label="Search"
      aria-keyshortcuts={getCommandPaletteAriaShortcut(apple)}
      onClick={palette.openPalette}
    >
      <MagnifyingGlass variant="line" size="16" />
      Search
      <Kbd kind="flat" size="small">
        {apple ? `${accelerator}K` : `${accelerator}+K`}
      </Kbd>
    </Button>
  );
};
