// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { KBD_MAC_KEYS, KBD_PC_KEYS } from '@nvidia/foundations-react-core';

/**
 * A shortcut is a sequence of steps pressed one after another, such as `['Mod+K']` or `['g', 'd']`.
 * A step is a key with optional `+`-joined modifiers. `Mod` is Command on Apple platforms and
 * Control everywhere else.
 */
export type Shortcut = readonly string[];

export const OPEN_PALETTE_COMMAND_ID = 'palette.toggle';
export const OPEN_PALETTE_SHORTCUT: Shortcut = ['Mod+K'];
export const SHOW_SHORTCUTS_COMMAND_ID = 'help.shortcuts';
export const SHOW_SHORTCUTS_SHORTCUT: Shortcut = ['?'];
export const TOGGLE_SIDEBAR_SHORTCUT: Shortcut = ['['];
/** List pages bind their create action to `c`, under the shared page-action id `create`. */
export const CREATE_SHORTCUT: Shortcut = ['c'];

/** `g` then a letter jumps to a page, keyed by the side-nav item id. */
export const GO_TO_SHORTCUTS: Readonly<Record<string, Shortcut>> = {
  dashboard: ['g', 'd'],
  agents: ['g', 'a'],
  'base-models': ['g', 'm'],
  'evaluation-results': ['g', 'e'],
  'dataset-list': ['g', 'f'],
  jobs: ['g', 'j'],
  settings: ['g', 's'],
};

/** How long a partial sequence (the `g` of `g d`) waits for its next key. */
export const SEQUENCE_TIMEOUT_MS = 1000;

const MODIFIER_ORDER = ['Control', 'Alt', 'Meta', 'Shift'] as const;
type Modifier = (typeof MODIFIER_ORDER)[number];
const MODIFIER_KEYS = new Set<string>(MODIFIER_ORDER);

export const isMacPlatform = (): boolean =>
  typeof navigator !== 'undefined' && /Mac|iPhone|iPad|iPod/.test(navigator.userAgent);

/**
 * Shift only counts for letters and named keys. For punctuation it is already folded into the
 * character (`?` is Shift+/ on a US layout), and requiring it would break other layouts.
 */
const shiftIsSignificant = (key: string) => key.length > 1 || /^[a-z]$/i.test(key);

const canonical = (modifiers: ReadonlySet<Modifier>, key: string): string => {
  const ordered = MODIFIER_ORDER.filter(
    (m) => modifiers.has(m) && (m !== 'Shift' || shiftIsSignificant(key))
  );
  return [...ordered, key.length === 1 ? key.toLowerCase() : key].join('+');
};

const parseStep = (step: string, mac: boolean): { modifiers: Set<Modifier>; key: string } => {
  const parts = step.split('+');
  const key = parts.pop() ?? '';
  const modifiers = new Set<Modifier>();
  for (const part of parts) {
    if (part === 'Mod') {
      modifiers.add(mac ? 'Meta' : 'Control');
    } else if ((MODIFIER_ORDER as readonly string[]).includes(part)) {
      modifiers.add(part as Modifier);
    }
  }
  return { modifiers, key };
};

/** Canonical form of a declared step, comparable with {@link eventToStep}. */
export const normalizeStep = (step: string, mac: boolean): string => {
  const { modifiers, key } = parseStep(step, mac);
  return canonical(modifiers, key);
};

/** Canonical form of a key press, or null for a bare modifier press. */
export const eventToStep = (event: KeyboardEvent): string | null => {
  if (MODIFIER_KEYS.has(event.key)) return null;
  const modifiers = new Set<Modifier>();
  if (event.ctrlKey) modifiers.add('Control');
  if (event.altKey) modifiers.add('Alt');
  if (event.metaKey) modifiers.add('Meta');
  if (event.shiftKey) modifiers.add('Shift');
  return canonical(modifiers, event.key);
};

/**
 * A shortcut with any step lacking Control, Alt, or Meta. These fire on plain typing, so a user
 * must be able to turn them off (WCAG 2.1.4).
 */
export const isSingleKeyShortcut = (shortcut: Shortcut): boolean =>
  shortcut.some((step) => {
    const { modifiers } = parseStep(step, false);
    return !(modifiers.has('Control') || modifiers.has('Alt') || modifiers.has('Meta'));
  });

/**
 * Two shortcuts collide when one is the other or begins it: with `g` bound, `g d` could never
 * fire, because the listener runs `g` as soon as it is pressed.
 */
export const shortcutsConflict = (a: Shortcut, b: Shortcut, mac: boolean): boolean => {
  const left = a.map((step) => normalizeStep(step, mac));
  const right = b.map((step) => normalizeStep(step, mac));
  const shorter = left.length <= right.length ? left : right;
  const longer = shorter === left ? right : left;
  return shorter.length > 0 && shorter.every((step, i) => longer[i] === step);
};

/** Whether a shortcut responds to the keyboard, given the user's single-key setting. */
export const isShortcutActive = (shortcut: Shortcut, singleKeyShortcutsEnabled: boolean): boolean =>
  singleKeyShortcutsEnabled || !isSingleKeyShortcut(shortcut);

/**
 * Focus is somewhere typing belongs: a field, rich text, or a code editor. Plain-key shortcuts
 * stay quiet there.
 */
export const isEditableTarget = (target: Element): boolean => {
  if (target instanceof HTMLInputElement) {
    return !['checkbox', 'radio', 'button', 'submit', 'reset', 'range', 'color', 'file'].includes(
      target.type
    );
  }
  if (target instanceof HTMLTextAreaElement || target instanceof HTMLSelectElement) return true;
  if (target instanceof HTMLElement && target.isContentEditable) return true;
  return (
    target.closest(
      '[contenteditable=""], [contenteditable="true"], [role="textbox"], .monaco-editor, .cm-editor'
    ) !== null
  );
};

/** Focus is inside a dialog, whose own keys take priority over page-level shortcuts. */
export const isInsideDialog = (target: Element): boolean =>
  target.closest('dialog, [role="dialog"], [role="alertdialog"]') !== null;

const keyLabel = (key: string, mac: boolean): string => {
  const keys = mac ? KBD_MAC_KEYS : KBD_PC_KEYS;
  switch (key) {
    case 'Enter':
      return keys.enter;
    case 'Escape':
      return keys.escape;
    case 'Tab':
      return keys.tab;
    case ' ':
      return keys.space;
    case 'ArrowUp':
      return keys.arrowUp;
    case 'ArrowDown':
      return keys.arrowDown;
    case 'ArrowLeft':
      return keys.arrowLeft;
    case 'ArrowRight':
      return keys.arrowRight;
    default:
      return key.length === 1 ? key.toUpperCase() : key;
  }
};

/** Keycap labels for one step, in platform order, e.g. `['⌘', 'K']` or `['Ctrl', 'K']`. */
export const stepLabels = (step: string, mac: boolean): string[] => {
  const keys = mac ? KBD_MAC_KEYS : KBD_PC_KEYS;
  const { modifiers, key } = parseStep(step, mac);
  const labels: string[] = [];
  if (modifiers.has('Control')) labels.push(mac ? keys.control : keys.accelerator);
  if (modifiers.has('Alt')) labels.push(keys.alt);
  if (modifiers.has('Meta')) labels.push(mac ? keys.accelerator : keys.platform);
  if (modifiers.has('Shift') && shiftIsSignificant(key)) labels.push(keys.shift);
  labels.push(keyLabel(key, mac));
  return labels;
};

/**
 * The `aria-keyshortcuts` value for a single-step shortcut. ARIA has no syntax for sequences (a
 * space separates alternatives), so multi-step shortcuts get none.
 */
export const ariaKeyShortcut = (shortcut: Shortcut, mac: boolean): string | undefined => {
  if (shortcut.length !== 1) return undefined;
  const { modifiers, key } = parseStep(shortcut[0], mac);
  const ordered = MODIFIER_ORDER.filter(
    (m) => modifiers.has(m) && (m !== 'Shift' || shiftIsSignificant(key))
  );
  return [...ordered, key.length === 1 ? key.toUpperCase() : key].join('+');
};
