// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { Flex, Modal, Stack, Switch, Text } from '@nvidia/foundations-react-core';
import {
  useCommandRegistryActions,
  useCommandRegistryState,
} from '@studio/components/CommandPalette/hooks';
import { ShortcutKeys } from '@studio/components/CommandPalette/ShortcutKeys';
import { isShortcutActive } from '@studio/components/CommandPalette/shortcuts';
import { COMMAND_SECTIONS } from '@studio/components/CommandPalette/types';
import type { FC } from 'react';

/** Every shortcut currently registered, grouped like the palette, plus the single-key opt-out. */
export const ShortcutsHelpModal: FC = () => {
  const { commands, helpOpen, isMac, singleKeyShortcutsEnabled, setSingleKeyShortcutsEnabled } =
    useCommandRegistryState();
  const actions = useCommandRegistryActions();

  const sections = COMMAND_SECTIONS.map((section) => ({
    section,
    commands: commands.filter((c) => c.section === section && c.shortcut),
  })).filter((s) => s.commands.length > 0);

  return (
    <Modal
      open={helpOpen}
      onOpenChange={(open) => actions?.setHelpOpen(open)}
      slotHeading="Keyboard shortcuts"
    >
      <Stack gap="density-xl">
        {sections.map(({ section, commands: sectionCommands }) => (
          <Stack key={section} gap="density-sm" asChild>
            <section aria-label={section}>
              <Text kind="label/bold/sm" color="secondary">
                {section}
              </Text>
              {sectionCommands.map((command) => {
                if (!command.shortcut) return null;
                const off = !isShortcutActive(command.shortcut, singleKeyShortcutsEnabled);
                return (
                  <Flex
                    key={command.id}
                    justify="between"
                    align="center"
                    gap="density-md"
                    data-testid={`shortcut-${command.id}`}
                    data-off={off || undefined}
                  >
                    <Text kind="body/regular/md" color={off ? 'secondary' : undefined}>
                      {command.title}
                    </Text>
                    {/* Still shown when off, so turning the switch back on restores known keys. */}
                    <span className={off ? 'opacity-40 line-through' : undefined}>
                      <ShortcutKeys shortcut={command.shortcut} isMac={isMac} />
                      {/* The dimming is visual only; screen readers hear this instead. */}
                      {off && <span className="sr-only"> (off)</span>}
                    </span>
                  </Flex>
                );
              })}
            </section>
          </Stack>
        ))}
        <Stack gap="density-xs">
          <Switch
            slotLabel="Single-key shortcuts"
            checked={singleKeyShortcutsEnabled}
            onCheckedChange={(checked) => setSingleKeyShortcutsEnabled(checked === true)}
          />
          <Text kind="body/regular/sm" color="secondary">
            Shortcuts without {isMac ? '⌘' : 'Ctrl'}, such as G then D. Turn them off if you use
            speech input or trigger them by accident.
          </Text>
        </Stack>
      </Stack>
    </Modal>
  );
};
