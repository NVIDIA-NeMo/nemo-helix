// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { Command, type CommandEntry } from '@nvidia/foundations-react-core';
import {
  useCommandRegistryActions,
  useCommandRegistryState,
} from '@studio/components/CommandPalette/hooks';
import { ShortcutKeys } from '@studio/components/CommandPalette/ShortcutKeys';
import { ariaKeyShortcut } from '@studio/components/CommandPalette/shortcuts';
import { COMMAND_SECTIONS } from '@studio/components/CommandPalette/types';
import { useMemo, type FC } from 'react';

export const CommandPalette: FC = () => {
  const { commands, paletteOpen, isMac } = useCommandRegistryState();
  const actions = useCommandRegistryActions();

  const items = useMemo<CommandEntry[]>(
    () =>
      COMMAND_SECTIONS.map((section) => ({
        kind: 'section' as const,
        slotHeading: section,
        items: commands
          .filter((command) => command.section === section && !command.hidden)
          .map((command) => ({
            children: command.title,
            filterValue: [command.title, ...(command.keywords ?? [])].join(' '),
            slotStart: command.icon,
            slotEnd: command.shortcut ? (
              <ShortcutKeys shortcut={command.shortcut} isMac={isMac} />
            ) : undefined,
            onSelect: command.perform,
            attributes: {
              CommandItem: {
                'aria-keyshortcuts': command.shortcut
                  ? ariaKeyShortcut(command.shortcut, isMac)
                  : undefined,
              },
            },
          })),
      })).filter((section) => section.items.length > 0),
    [commands, isMac]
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
