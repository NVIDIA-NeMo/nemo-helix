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
    if (steps.length < sequence.length) continue;
    if (!sequence.every((step, i) => steps[i] === step)) continue;
    if (steps.length === sequence.length) exact ??= command;
    else isPrefix = true;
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
  const [storedSingleKey = true, setStoredSingleKey] = useLocalStorage<boolean>(
    SINGLE_KEY_SHORTCUTS_KEY,
    true
  );
  // Held in memory too: if storage is blocked, the write is dropped, and the opt-out must still
  // work for this session (WCAG 2.1.4). Storage only carries the choice to the next visit.
  const [sessionSingleKey, setSessionSingleKey] = useState<boolean>();
  const singleKeyShortcutsEnabled = sessionSingleKey ?? storedSingleKey !== false;
  const setSingleKeyShortcutsEnabled = useCallback(
    (enabled: boolean) => {
      setSessionSingleKey(enabled);
      setStoredSingleKey(enabled);
    },
    [setStoredSingleKey]
  );
  const [storedOverrides, setStoredOverrides] = useLocalStorage<ShortcutOverrides>(
    SHORTCUT_OVERRIDES_KEY,
    {}
  );
  // Like the single-key setting, remaps hold for the session even if the storage write fails.
  const [sessionOverrides, setSessionOverrides] = useState<ShortcutOverrides>();
  const shortcutOverrides = useMemo<ShortcutOverrides>(
    () => sessionOverrides ?? (isOverrides(storedOverrides) ? storedOverrides : {}),
    [sessionOverrides, storedOverrides]
  );
  const saveOverrides = useCallback(
    (next: ShortcutOverrides) => {
      setSessionOverrides(next);
      setStoredOverrides(next);
    },
    [setStoredOverrides]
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
      register: (sourceId, next) => setSources((prev) => new Map(prev).set(sourceId, next)),
      unregister: (sourceId) =>
        setSources((prev) => {
          if (!prev.has(sourceId)) return prev;
          const next = new Map(prev);
          next.delete(sourceId);
          return next;
        }),
      setPaletteOpen,
      setHelpOpen,
    }),
    []
  );

  // The listener is installed once and reads the latest bindings through a ref.
  const shortcutsRef = useRef<Bound[]>([]);
  const shortcuts = useMemo(
    () =>
      commands.flatMap((command): Bound[] => {
        const { shortcut } = command;
        if (!shortcut || !isShortcutActive(shortcut, singleKeyShortcutsEnabled)) return [];
        return [
          {
            command,
            steps: shortcut.map((step) => normalizeStep(step, isMac)),
            // A user may remap a global command onto a plain key; it then must not eat typing.
            global: !!command.global && !isSingleKeyShortcut(shortcut),
          },
        ];
      }),
    [commands, singleKeyShortcutsEnabled, isMac]
  );
  // Written after commit, never during render: a render React discards must not change what the
  // keyboard does.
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

    // Bubble phase, so a focused widget that handles a key itself can preventDefault first.
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.repeat) return;
      if (event.defaultPrevented || event.isComposing) {
        // Another handler (or an IME) used this key, so it breaks any sequence in progress:
        // `g`, then a key a grid handles, then `d` must not reach the dashboard.
        resetPending();
        return;
      }
      const step = eventToStep(event);
      if (!step) return;

      const target = event.target instanceof Element ? event.target : null;
      const guarded = target !== null && (isEditableTarget(target) || isInsideDialog(target));
      const candidates = guarded
        ? shortcutsRef.current.filter((bound) => bound.global)
        : shortcutsRef.current;

      let sequence = [...pending, step];
      let result = match(candidates, sequence);
      // A key that breaks a sequence may still start (or be) a shortcut of its own.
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
