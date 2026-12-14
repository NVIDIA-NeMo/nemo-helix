// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import {
  ActionsContext,
  StateContext,
  type CommandRegistryActions,
  type CommandRegistryState,
} from '@studio/components/CommandPalette/context';
import {
  eventToStep,
  isEditableTarget,
  isInsideDialog,
  isMacPlatform,
  isShortcutActive,
  isSingleKeyShortcut,
  normalizeStep,
  SEQUENCE_TIMEOUT_MS,
  type Shortcut,
} from '@studio/components/CommandPalette/shortcuts';
import type {
  ResolvedCommand,
  ShortcutOverrides,
  StudioCommand,
} from '@studio/components/CommandPalette/types';
import { useLocalStorage } from '@studio/util/hooks/useLocalStorage';
import { SHORTCUT_OVERRIDES_KEY, SINGLE_KEY_SHORTCUTS_KEY } from '@studio/util/localStorage';
import {
  useCallback,
  useEffect,
  useLayoutEffect,
  useMemo,
  useRef,
  useState,
  type FC,
  type ReactNode,
} from 'react';

interface Bound {
  command: ResolvedCommand;
  steps: readonly string[];
  /** Fires while focus is in a field or dialog. */
  global: boolean;
}

type MatchResult = { exact?: ResolvedCommand; isPrefix: boolean };

const match = (candidates: readonly Bound[], sequence: readonly string[]): MatchResult => {
  let exact: ResolvedCommand | undefined;
  let isPrefix = false;
  for (const { command, steps } of candidates) {
    if (steps.length < sequence.length) {
      continue;
    }
    if (!sequence.every((step, i) => steps[i] === step)) {
      continue;
    }
    if (steps.length === sequence.length) {
      exact ??= command;
    } else {
      isPrefix = true;
    }
  }
  return { exact, isPrefix };
};

const isOverrides = (value: unknown): value is ShortcutOverrides =>
  typeof value === 'object' && value !== null && !Array.isArray(value);

const resolve = (command: StudioCommand, overrides: ShortcutOverrides): ResolvedCommand => {
  if (!Object.hasOwn(overrides, command.id)) {
    return { ...command, defaultShortcut: command.shortcut, shortcutOverridden: false };
  }
  const override = overrides[command.id];
  return {
    ...command,
    shortcut: Array.isArray(override) && override.length > 0 ? override : undefined,
    defaultShortcut: command.shortcut,
    shortcutOverridden: true,
  };
};

export const CommandRegistry: FC<{ children: ReactNode }> = ({ children }) => {
  const [sources, setSources] = useState<ReadonlyMap<string, readonly StudioCommand[]>>(
    () => new Map()
  );
  const [paletteOpen, setPaletteOpen] = useState(false);
  const [helpOpen, setHelpOpen] = useState(false);
  const [storedSingleKey = true, setSingleKeyShortcutsEnabled] = useLocalStorage<boolean>(
    SINGLE_KEY_SHORTCUTS_KEY,
    true
  );
  const singleKeyShortcutsEnabled = storedSingleKey !== false;
  const [storedOverrides, saveOverrides] = useLocalStorage<ShortcutOverrides>(
    SHORTCUT_OVERRIDES_KEY,
    {}
  );
  const shortcutOverrides = useMemo<ShortcutOverrides>(
    () => (isOverrides(storedOverrides) ? storedOverrides : {}),
    [storedOverrides]
  );
  const isMac = useMemo(isMacPlatform, []);

  const commands = useMemo(
    () => [...sources.values()].flat().map((command) => resolve(command, shortcutOverrides)),
    [sources, shortcutOverrides]
  );

  const setShortcutOverride = useCallback(
    (commandId: string, shortcut: Shortcut | null) =>
      saveOverrides({ ...shortcutOverrides, [commandId]: shortcut }),
    [shortcutOverrides, saveOverrides]
  );
  const resetShortcut = useCallback(
    (commandId: string) => {
      const next = { ...shortcutOverrides };
      delete next[commandId];
      saveOverrides(next);
    },
    [shortcutOverrides, saveOverrides]
  );
  const resetAllShortcuts = useCallback(() => saveOverrides({}), [saveOverrides]);

  const actions = useMemo<CommandRegistryActions>(
    () => ({
      register: (sourceId, next) =>
        setSources((prev) => {
          // Table rows render page-command menus that offer nothing; skip their state updates.
          if (next.length === 0 && !prev.has(sourceId)) {
            return prev;
          }
          return new Map(prev).set(sourceId, next);
        }),
      unregister: (sourceId) =>
        setSources((prev) => {
          if (!prev.has(sourceId)) {
            return prev;
          }
          const next = new Map(prev);
          next.delete(sourceId);
          return next;
        }),
      setPaletteOpen,
      setHelpOpen,
    }),
    []
  );

  const shortcutsRef = useRef<Bound[]>([]);
  const shortcuts = useMemo(
    () =>
      commands.flatMap((command): Bound[] => {
        const { shortcut } = command;
        if (!shortcut || !isShortcutActive(shortcut, singleKeyShortcutsEnabled)) {
          return [];
        }
        return [
          {
            command,
            steps: shortcut.map((step) => normalizeStep(step, isMac)),
            // A global command remapped onto a plain key must not eat typing.
            global: !!command.global && !isSingleKeyShortcut(shortcut),
          },
        ];
      }),
    [commands, singleKeyShortcutsEnabled, isMac]
  );
  // After commit, so a discarded render can't change what the keyboard does.
  useLayoutEffect(() => {
    shortcutsRef.current = shortcuts;
  }, [shortcuts]);

  useEffect(() => {
    let pending: string[] = [];
    let timer: ReturnType<typeof setTimeout> | undefined;
    const resetPending = () => {
      pending = [];
      clearTimeout(timer);
    };

    // Bubble phase, so a focused widget can claim a key first.
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.repeat) {
        return;
      }
      if (event.defaultPrevented || event.isComposing) {
        // A key used elsewhere breaks any sequence in progress.
        resetPending();
        return;
      }
      const step = eventToStep(event);
      if (!step) {
        return;
      }

      const target = event.target instanceof Element ? event.target : null;
      const guarded = target !== null && (isEditableTarget(target) || isInsideDialog(target));
      const candidates = guarded
        ? shortcutsRef.current.filter((bound) => bound.global)
        : shortcutsRef.current;

      let sequence = [...pending, step];
      let result = match(candidates, sequence);
      // A key that breaks a sequence may still start one of its own.
      if (!result.exact && !result.isPrefix && pending.length > 0) {
        sequence = [step];
        result = match(candidates, sequence);
      }

      resetPending();
      if (result.exact) {
        event.preventDefault();
        result.exact.perform();
      } else if (result.isPrefix) {
        event.preventDefault();
        pending = sequence;
        timer = setTimeout(resetPending, SEQUENCE_TIMEOUT_MS);
      }
    };

    window.addEventListener('keydown', onKeyDown);
    return () => {
      window.removeEventListener('keydown', onKeyDown);
      clearTimeout(timer);
    };
  }, []);

  const state = useMemo<CommandRegistryState>(
    () => ({
      commands,
      paletteOpen,
      helpOpen,
      singleKeyShortcutsEnabled,
      setSingleKeyShortcutsEnabled,
      shortcutOverrides,
      setShortcutOverride,
      resetShortcut,
      resetAllShortcuts,
      isMac,
    }),
    [
      commands,
      paletteOpen,
      helpOpen,
      singleKeyShortcutsEnabled,
      setSingleKeyShortcutsEnabled,
      shortcutOverrides,
      setShortcutOverride,
      resetShortcut,
      resetAllShortcuts,
      isMac,
    ]
  );

  return (
    <ActionsContext.Provider value={actions}>
      <StateContext.Provider value={state}>{children}</StateContext.Provider>
    </ActionsContext.Provider>
  );
};
