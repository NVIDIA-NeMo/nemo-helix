// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { KBD_MAC_KEYS, KBD_PC_KEYS } from '@nvidia/foundations-react-core';

/** Input types that take no typed text, so a printable key pressed in one is not "typing". */
const NON_TEXT_INPUT_TYPES: ReadonlySet<string> = new Set([
  'button',
  'checkbox',
  'color',
  'file',
  'hidden',
  'image',
  'radio',
  'range',
  'reset',
  'submit',
]);

/** Anything else a user can type into: rich-text editors, custom text widgets. */
const TEXT_ENTRY_SELECTOR = [
  '[contenteditable]:not([contenteditable="false"])',
  '[role="textbox"]',
  '[role="searchbox"]',
  '[role="combobox"]',
  '[role="spinbutton"]',
].join(', ');

/**
 * Widgets that use printable keys themselves (menu and listbox typeahead, grid navigation), and
 * dialogs, which hold focus while they're open. A single-key shortcut must not fire inside them.
 */
const KEY_OWNING_SELECTOR = [
  '[role="menu"]',
  '[role="menubar"]',
  '[role="listbox"]',
  '[role="grid"]',
  '[role="treegrid"]',
  '[role="tree"]',
  '[role="application"]',
  'dialog',
  '[role="dialog"]',
  '[role="alertdialog"]',
].join(', ');

/** True when a key press on `target` would type text. */
export const isEditableTarget = (target: EventTarget | null): boolean => {
  if (!(target instanceof Element)) return false;
  if (target instanceof HTMLInputElement) return !NON_TEXT_INPUT_TYPES.has(target.type);
  if (target instanceof HTMLTextAreaElement || target instanceof HTMLSelectElement) return true;
  return target.closest(TEXT_ENTRY_SELECTOR) !== null;
};

/**
 * True when a single-key shortcut (`/`, `?`, `g` then a letter) must leave this key press alone:
 * the user is typing, a focused widget owns the key or already handled it, or a modifier other
 * than Shift is held.
 */
export const shouldIgnoreSingleKeyShortcut = (event: KeyboardEvent): boolean => {
  if (event.defaultPrevented || event.isComposing) return true;
  if (event.metaKey || event.ctrlKey || event.altKey) return true;
  if (isEditableTarget(event.target)) return true;
  return event.target instanceof Element && event.target.closest(KEY_OWNING_SELECTOR) !== null;
};

/** Apple keyboards put the shortcut modifier on Command; everything else uses Control. */
export const isApplePlatform = (): boolean => /Mac|iPhone|iPad|iPod/i.test(navigator.userAgent);

/** ⌘K on Apple platforms, Ctrl+K elsewhere. Ctrl+K on a Mac stays the text-field "kill line". */
export const isCommandPaletteChord = (
  event: KeyboardEvent,
  apple: boolean = isApplePlatform()
): boolean => {
  // Autofill dispatches keydown events with no `key`.
  if (String(event.key).toLowerCase() !== 'k' || event.altKey || event.shiftKey) return false;
  return apple ? event.metaKey && !event.ctrlKey : event.ctrlKey && !event.metaKey;
};

export type ShortcutKeyLabels = typeof KBD_MAC_KEYS | typeof KBD_PC_KEYS;

/** Key glyphs as this platform's keyboard prints them, for `Kbd`. */
export const getShortcutKeyLabels = (apple: boolean = isApplePlatform()): ShortcutKeyLabels =>
  apple ? KBD_MAC_KEYS : KBD_PC_KEYS;

/** The palette chord in `aria-keyshortcuts` syntax. */
export const getCommandPaletteAriaShortcut = (apple: boolean = isApplePlatform()): string =>
  apple ? 'Meta+K' : 'Control+K';
