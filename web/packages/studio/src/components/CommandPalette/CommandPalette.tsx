// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { Command, type CommandEntry } from '@nvidia/foundations-react-core';
import {
  useCommandRegistryActions,
  useCommandRegistryState,
} from '@studio/components/CommandPalette/hooks';
import { ShortcutKeys } from '@studio/components/CommandPalette/ShortcutKeys';
import { ariaKeyShortcut, isShortcutActive } from '@studio/components/CommandPalette/shortcuts';
import { COMMAND_SECTIONS } from '@studio/components/CommandPalette/types';
import { useMemo, type FC } from 'react';

export const CommandPalette: FC = () => {
  const { commands, paletteOpen, isMac, singleKeyShortcutsEnabled } = useCommandRegistryState();
  const actions = useCommandRegistryActions();

  const items = useMemo<CommandEntry[]>(
    () =>
      COMMAND_SECTIONS.map((section) => ({
        kind: 'section' as const,
        slotHeading: section,
        items: commands
          .filter((command) => command.section === section && !command.hidden)
          .map((command) => {
            // A shortcut the user turned off is not advertised, so the hint never lies.
            const shortcut =
              command.shortcut && isShortcutActive(command.shortcut, singleKeyShortcutsEnabled)
                ? command.shortcut
                : undefined;
            return {
              children: command.title,
              filterValue: [command.title, ...(command.keywords ?? [])].join(' '),
              slotStart: command.icon,
              slotEnd: shortcut ? <ShortcutKeys shortcut={shortcut} isMac={isMac} /> : undefined,
              onSelect: command.perform,
              attributes: {
                CommandItem: {
                  'aria-keyshortcuts': shortcut ? ariaKeyShortcut(shortcut, isMac) : undefined,
                },
              },
            };
          }),
      })).filter((section) => section.items.length > 0),
    [commands, isMac, singleKeyShortcutsEnabled]
  );

  return (
    <Command
      aria-label="Command palette"
      placeholder="Search pages and actions…"
      emptyStateMessage="No matching commands"
      open={paletteOpen}
      onOpenChange={(open) => actions?.setPaletteOpen(open)}
      items={items}
    />
  );
};
