// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { Flex, Modal, Stack, Switch, Text } from '@nvidia/foundations-react-core';
import {
  useCommandRegistryActions,
  useCommandRegistryState,
} from '@studio/components/CommandPalette/hooks';
import { ShortcutKeys } from '@studio/components/CommandPalette/ShortcutKeys';
import { isSingleKeyShortcut } from '@studio/components/CommandPalette/shortcuts';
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
                const disabled =
                  !singleKeyShortcutsEnabled &&
                  command.shortcut !== undefined &&
                  isSingleKeyShortcut(command.shortcut);
                return (
                  <Flex key={command.id} justify="between" align="center" gap="density-md">
                    <Text kind="body/regular/md" color={disabled ? 'secondary' : undefined}>
                      {command.title}
                    </Text>
                    {command.shortcut && <ShortcutKeys shortcut={command.shortcut} isMac={isMac} />}
                  </Flex>
                );
              })}
            </section>
          </Stack>
        ))}
        <Switch
          slotLabel="Single-key shortcuts (such as G then D)"
          checked={singleKeyShortcutsEnabled}
          onCheckedChange={(checked) => setSingleKeyShortcutsEnabled(checked === true)}
        />
      </Stack>
    </Modal>
  );
};
