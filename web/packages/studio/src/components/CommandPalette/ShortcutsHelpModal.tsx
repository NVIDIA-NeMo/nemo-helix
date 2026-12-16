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
  off: boolean;
  recording: boolean;
  recordedSteps: string[];
  onChange: () => void;
  onCancel: () => void;
  onClear: () => void;
  onReset: () => void;
}

interface ActionButtonProps {
  /** A single verb. */
  label: string;
  /** Read after "<label> shortcut", e.g. "for Collapse sidebar". */
  target: string;
  icon: ReactNode;
  onClick: () => void;
}

const ActionButton: FC<ActionButtonProps> = ({ label, target, icon, onClick }) => (
  <span className="inline-flex w-8 justify-center">
    {/* Portaled: WebKit offsets a tooltip anchored inside a modal. */}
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
          {off ? <span className="sr-only"> (off)</span> : null}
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
      className="group"
      data-testid={`shortcut-${command.id}`}
      data-off={off || undefined}
    >
      <Flex align="center" gap="density-sm">
        <Text kind="body/regular/md" color={off ? 'secondary' : undefined}>
          {command.title}
        </Text>
        {/* Reset only shows on hover now, so this is what marks a changed shortcut. */}
        {command.shortcutOverridden ? (
          <Text kind="body/regular/xs" color="secondary">
            Custom
          </Text>
        ) : null}
      </Flex>
      <Flex align="center" gap="density-sm">
        {/* Fixed width and packed against the keys, so they sit beside whatever a row shows. */}
        <Flex align="center" justify="end" className="w-24 shrink-0">
          {recording ? (
            <Button kind="tertiary" size="small" onClick={onCancel}>
              Cancel
            </Button>
          ) : (
            // Revealed on hover, or when focus reaches a button, like VS Code's keybindings.
            // Touch screens can't hover, so they always show. Modify sits on the end, as the
            // one action every row has, so the others never float in a gap.
            <Flex
              align="center"
              className="opacity-0 transition-opacity group-focus-within:opacity-100 group-hover:opacity-100 [@media(hover:none)]:opacity-100"
            >
              {command.shortcutOverridden ? (
                <ActionButton
                  label="Reset"
                  target={target}
                  onClick={onReset}
                  icon={<Reset size="14" aria-hidden />}
                />
              ) : null}
              {command.shortcut ? (
                <ActionButton
                  label="Clear"
                  target={target}
                  onClick={onClear}
                  icon={<Close size="14" aria-hidden />}
                />
              ) : null}
              <ActionButton
                label="Modify"
                target={target}
                onClick={onChange}
                icon={<Pencil size="14" aria-hidden />}
              />
            </Flex>
          )}
        </Flex>
        {renderKeys()}
      </Flex>
    </Flex>
  );
};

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

  /** Warns and returns true when another command already uses `shortcut`, or a prefix of it. */
  const blockedByClash = (id: string, shortcut: Shortcut): boolean => {
    const clash = commands.find(
      (other) =>
        other.id !== id && other.shortcut && shortcutsConflict(shortcut, other.shortcut, isMac)
    );
    setConflict(
      clash ? `That shortcut overlaps with "${clash.title}". Change or clear that one first.` : null
    );
    return !!clash;
  };

  const recorder = useShortcutRecorder((id: string, shortcut: Shortcut) => {
    if (!blockedByClash(id, shortcut)) {
      setShortcutOverride(id, shortcut);
    }
  });

  // A pending recording would otherwise save over these once its timer fires.
  const stopRecording = () => {
    recorder.cancel();
    setConflict(null);
  };

  const resetOne = (command: ResolvedCommand) => {
    stopRecording();
    // Another command may have been moved onto this default since.
    if (command.defaultShortcut && blockedByClash(command.id, command.defaultShortcut)) {
      return;
    }
    resetShortcut(command.id);
  };

  // Registration order, so a row stays put when its shortcut changes.
  const sections = COMMAND_SECTIONS.map((section) => ({
    section,
    commands: commands.filter((c) => c.section === section),
  })).filter((s) => s.commands.length > 0);

  const onOpenChange = (open: boolean) => {
    if (!open) {
      stopRecording();
    }
    actions?.setHelpOpen(open);
  };

  return (
    <Modal
      open={helpOpen}
      onOpenChange={onOpenChange}
      onEscapeKeyDown={(event) => {
        if (recorder.recordingId) {
          event.preventDefault();
        }
      }}
      slotHeading="Keyboard shortcuts"
    >
      <Stack gap="density-xl">
        {/* Always mounted, since screen readers skip a live region that appears with its text.
            Out of flow, so it adds no gap while empty; the banner is its visual twin. */}
        <div role="status" className="sr-only">
          {conflict}
        </div>
        {conflict ? (
          <Banner kind="inline" status="warning" aria-hidden>
            {conflict}
          </Banner>
        ) : null}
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
                  onClear={() => {
                    stopRecording();
                    setShortcutOverride(command.id, null);
                  }}
                  onReset={() => resetOne(command)}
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
          {Object.keys(shortcutOverrides).length > 0 ? (
            <Button
              kind="tertiary"
              size="small"
              onClick={() => {
                stopRecording();
                resetAllShortcuts();
              }}
            >
              Reset all shortcuts
            </Button>
          ) : null}
        </Flex>
      </Stack>
    </Modal>
  );
};
