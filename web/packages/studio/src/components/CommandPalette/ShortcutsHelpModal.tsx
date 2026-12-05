// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { Close, Pencil, Reset } from '@nemo/icons/icons';
import {
  Banner,
  Button,
  Flex,
  Modal,
  Stack,
  Switch,
  Text,
  Tooltip,
} from '@nvidia/foundations-react-core';
import {
  useCommandRegistryActions,
  useCommandRegistryState,
} from '@studio/components/CommandPalette/hooks';
import { ShortcutKeys } from '@studio/components/CommandPalette/ShortcutKeys';
import {
  isShortcutActive,
  SHOW_SHORTCUTS_COMMAND_ID,
  shortcutsConflict,
  type Shortcut,
} from '@studio/components/CommandPalette/shortcuts';
import { COMMAND_SECTIONS, type ResolvedCommand } from '@studio/components/CommandPalette/types';
import { useShortcutRecorder } from '@studio/components/CommandPalette/useShortcutRecorder';
import { useState, type FC, type ReactNode } from 'react';

interface RowProps {
  command: ResolvedCommand;
  isMac: boolean;
  /** The shortcut is set but single-key shortcuts are turned off. */
  off: boolean;
  recording: boolean;
  recordedSteps: string[];
  onChange: () => void;
  onCancel: () => void;
  onClear: () => void;
  onReset: () => void;
}

interface ActionSlotProps {
  /** Tooltip text, a single verb. The accessible name adds what it acts on. */
  label: string;
  /** What the shortcut does, read after "<label> shortcut", e.g. "for Collapse sidebar". */
  target: string;
  icon: ReactNode;
  /** Leave unset to keep the slot empty. */
  onClick?: () => void;
}

const ActionSlot: FC<ActionSlotProps> = ({ label, target, icon, onClick }) => (
  <span className="inline-flex w-8 justify-center">
    {onClick && (
      // Portaled out of the modal: WebKit offsets an anchored tooltip by the modal's position.
      // The longer delay keeps labels out of the way of people who already know the icons.
      <Tooltip slotContent={label} side="top" portal openDelayDuration={800}>
        <Button
          kind="tertiary"
          size="small"
          aria-label={`${label} shortcut ${target}`}
          onClick={onClick}
        >
          {icon}
        </Button>
      </Tooltip>
    )}
  </span>
);

const ShortcutRow: FC<RowProps> = ({
  command,
  isMac,
  off,
  recording,
  recordedSteps,
  onChange,
  onCancel,
  onClear,
  onReset,
}) => {
  // Titles that are only a noun (a page, this sheet) get a phrase saying what the shortcut does.
  const target =
    command.id === SHOW_SHORTCUTS_COMMAND_ID
      ? 'to show keyboard shortcuts'
      : command.section === 'Navigation'
        ? `for navigating to ${command.title}`
        : `for ${command.title}`;

  const renderKeys = () => {
    if (recording) {
      return recordedSteps.length > 0 ? (
        <ShortcutKeys shortcut={recordedSteps} isMac={isMac} />
      ) : (
        <Text kind="body/regular/sm" color="secondary" aria-live="polite">
          Press keys… (Esc to cancel)
        </Text>
      );
    }
    if (command.shortcut) {
      return (
        // Still shown when off, so turning the switch back on restores known keys.
        <span className={off ? 'opacity-40 line-through' : undefined}>
          <ShortcutKeys shortcut={command.shortcut} isMac={isMac} />
          {/* The dimming is visual only; screen readers hear this instead. */}
          {off && <span className="sr-only"> (off)</span>}
        </span>
      );
    }
    return (
      <Text kind="body/regular/sm" color="secondary">
        Not set
      </Text>
    );
  };

  return (
    <Flex
      justify="between"
      align="center"
      gap="density-md"
      data-testid={`shortcut-${command.id}`}
      data-off={off || undefined}
    >
      <Text kind="body/regular/md" color={off ? 'secondary' : undefined}>
        {command.title}
      </Text>
      <Flex align="center" gap="density-sm">
        {renderKeys()}
        {/* Fixed width with a slot per action, so keycaps line up and buttons never shift. */}
        <Flex align="center" justify="end" className="w-24 shrink-0">
          {recording ? (
            <Button kind="tertiary" size="small" onClick={onCancel}>
              Cancel
            </Button>
          ) : (
            <>
              <ActionSlot
                label="Modify"
                target={target}
                onClick={onChange}
                icon={<Pencil size="14" aria-hidden />}
              />
              <ActionSlot
                label="Clear"
                target={target}
                onClick={command.shortcut ? onClear : undefined}
                icon={<Close size="14" aria-hidden />}
              />
              <ActionSlot
                label="Reset"
                target={target}
                onClick={command.shortcutOverridden ? onReset : undefined}
                icon={<Reset size="14" aria-hidden />}
              />
            </>
          )}
        </Flex>
      </Flex>
    </Flex>
  );
};

/**
 * Every registered command and its shortcut, grouped like the palette. Users can record a new
 * shortcut for any command, clear one, or go back to the default, and can turn off single-key
 * shortcuts entirely (WCAG 2.1.4).
 */
export const ShortcutsHelpModal: FC = () => {
  const {
    commands,
    helpOpen,
    isMac,
    singleKeyShortcutsEnabled,
    setSingleKeyShortcutsEnabled,
    shortcutOverrides,
    setShortcutOverride,
    resetShortcut,
    resetAllShortcuts,
  } = useCommandRegistryState();
  const actions = useCommandRegistryActions();
  const [conflict, setConflict] = useState<string | null>(null);

  const recorder = useShortcutRecorder((id: string, shortcut: Shortcut) => {
    const clash = commands.find(
      (other) =>
        other.id !== id && other.shortcut && shortcutsConflict(shortcut, other.shortcut, isMac)
    );
    if (clash) {
      setConflict(`That shortcut overlaps with "${clash.title}". Change or clear that one first.`);
      return;
    }
    setConflict(null);
    setShortcutOverride(id, shortcut);
  });

  // Registration order, so a row stays put when its shortcut is changed or cleared.
  const sections = COMMAND_SECTIONS.map((section) => ({
    section,
    commands: commands.filter((c) => c.section === section),
  })).filter((s) => s.commands.length > 0);

  const onOpenChange = (open: boolean) => {
    if (!open) {
      recorder.cancel();
      setConflict(null);
    }
    actions?.setHelpOpen(open);
  };

  return (
    <Modal
      open={helpOpen}
      onOpenChange={onOpenChange}
      onEscapeKeyDown={(event) => {
        if (recorder.recordingId) event.preventDefault();
      }}
      slotHeading="Keyboard shortcuts"
    >
      <Stack gap="density-xl">
        {conflict && (
          <Banner kind="inline" status="warning">
            {conflict}
          </Banner>
        )}
        {sections.map(({ section, commands: sectionCommands }) => (
          <Stack key={section} gap="density-sm" asChild>
            <section aria-label={section}>
              <Text kind="label/bold/sm" color="secondary">
                {section}
              </Text>
              {sectionCommands.map((command) => (
                <ShortcutRow
                  key={command.id}
                  command={command}
                  isMac={isMac}
                  off={
                    !!command.shortcut &&
                    !isShortcutActive(command.shortcut, singleKeyShortcutsEnabled)
                  }
                  recording={recorder.recordingId === command.id}
                  recordedSteps={recorder.steps}
                  onChange={() => {
                    setConflict(null);
                    recorder.start(command.id);
                  }}
                  onCancel={recorder.cancel}
                  onClear={() => setShortcutOverride(command.id, null)}
                  onReset={() => resetShortcut(command.id)}
                />
              ))}
            </section>
          </Stack>
        ))}
        <Flex justify="between" align="start" gap="density-md">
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
          {Object.keys(shortcutOverrides).length > 0 && (
            <Button kind="tertiary" size="small" onClick={resetAllShortcuts}>
              Reset all shortcuts
            </Button>
          )}
        </Flex>
      </Stack>
    </Modal>
  );
};
