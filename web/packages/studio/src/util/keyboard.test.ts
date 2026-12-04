// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { KBD_MAC_KEYS, KBD_PC_KEYS } from '@nvidia/foundations-react-core';
import {
  getCommandPaletteAriaShortcut,
  getShortcutKeyLabels,
  isCommandPaletteChord,
  isEditableTarget,
  shouldIgnoreSingleKeyShortcut,
} from '@studio/util/keyboard';

const append = <K extends keyof HTMLElementTagNameMap>(
  tag: K,
  attributes: Record<string, string> = {},
  parent: Element = document.body
): HTMLElementTagNameMap[K] => {
  const element = document.createElement(tag);
  for (const [name, value] of Object.entries(attributes)) element.setAttribute(name, value);
  parent.append(element);
  return element;
};

/** Dispatches a keydown on `target` and hands back the event as listeners saw it. */
const keydownOn = (target: Element, init: KeyboardEventInit): KeyboardEvent => {
  let seen: KeyboardEvent | undefined;
  const listener = (event: Event) => {
    if (event instanceof KeyboardEvent) seen = event;
  };
  document.addEventListener('keydown', listener);
  target.dispatchEvent(new KeyboardEvent('keydown', { bubbles: true, cancelable: true, ...init }));
  document.removeEventListener('keydown', listener);
  if (!seen) throw new Error('keydown did not reach the document');
  return seen;
};

afterEach(() => {
  document.body.replaceChildren();
});

describe('isEditableTarget', () => {
  it.each(['text', 'search', 'email', 'number', 'password', 'url'])(
    'treats an <input type="%s"> as editable',
    (type) => {
      expect(isEditableTarget(append('input', { type }))).toBe(true);
    }
  );

  it.each(['checkbox', 'radio', 'button', 'submit', 'range'])(
    'treats an <input type="%s"> as not editable',
    (type) => {
      expect(isEditableTarget(append('input', { type }))).toBe(false);
    }
  );

  it('treats textareas, selects and anything inside a contenteditable as editable', () => {
    expect(isEditableTarget(append('textarea'))).toBe(true);
    expect(isEditableTarget(append('select'))).toBe(true);
    const editor = append('div', { contenteditable: 'true' });
    expect(isEditableTarget(append('span', {}, editor))).toBe(true);
  });

  it('treats custom text widgets as editable', () => {
    expect(isEditableTarget(append('div', { role: 'textbox' }))).toBe(true);
  });

  it('treats buttons, plain elements and a missing target as not editable', () => {
    expect(isEditableTarget(append('button'))).toBe(false);
    expect(isEditableTarget(append('div', { contenteditable: 'false' }))).toBe(false);
    expect(isEditableTarget(document.body)).toBe(false);
    expect(isEditableTarget(null)).toBe(false);
  });
});

describe('shouldIgnoreSingleKeyShortcut', () => {
  it('lets a plain key on the page through', () => {
    expect(shouldIgnoreSingleKeyShortcut(keydownOn(document.body, { key: '?' }))).toBe(false);
  });

  it('ignores a key typed into a field', () => {
    expect(shouldIgnoreSingleKeyShortcut(keydownOn(append('input'), { key: 'g' }))).toBe(true);
  });

  it.each(['menu', 'listbox', 'grid', 'dialog'])('ignores a key inside a role="%s"', (role) => {
    const widget = append('div', { role });
    expect(
      shouldIgnoreSingleKeyShortcut(keydownOn(append('button', {}, widget), { key: 'g' }))
    ).toBe(true);
  });

  it('ignores a key inside a <dialog>', () => {
    const dialog = append('dialog');
    expect(
      shouldIgnoreSingleKeyShortcut(keydownOn(append('button', {}, dialog), { key: '?' }))
    ).toBe(true);
  });

  it.each([{ ctrlKey: true }, { metaKey: true }, { altKey: true }])(
    'ignores a key held with %o',
    (modifier) => {
      expect(
        shouldIgnoreSingleKeyShortcut(keydownOn(document.body, { key: 'g', ...modifier }))
      ).toBe(true);
    }
  );

  it('lets Shift through, since ? needs it on most layouts', () => {
    expect(
      shouldIgnoreSingleKeyShortcut(keydownOn(document.body, { key: '?', shiftKey: true }))
    ).toBe(false);
  });
});

describe('isCommandPaletteChord', () => {
  const key = (init: KeyboardEventInit) => new KeyboardEvent('keydown', init);

  it('is Command+K on Apple platforms', () => {
    expect(isCommandPaletteChord(key({ key: 'k', metaKey: true }), true)).toBe(true);
    expect(isCommandPaletteChord(key({ key: 'K', metaKey: true }), true)).toBe(true);
    expect(isCommandPaletteChord(key({ key: 'k', ctrlKey: true }), true)).toBe(false);
  });

  it('is Control+K everywhere else', () => {
    expect(isCommandPaletteChord(key({ key: 'k', ctrlKey: true }), false)).toBe(true);
    expect(isCommandPaletteChord(key({ key: 'k', metaKey: true }), false)).toBe(false);
  });

  it('rejects extra modifiers and other keys', () => {
    expect(isCommandPaletteChord(key({ key: 'k', metaKey: true, shiftKey: true }), true)).toBe(
      false
    );
    expect(isCommandPaletteChord(key({ key: 'k', ctrlKey: true, altKey: true }), false)).toBe(
      false
    );
    expect(isCommandPaletteChord(key({ key: 'j', ctrlKey: true }), false)).toBe(false);
    expect(isCommandPaletteChord(key({ key: 'k' }), false)).toBe(false);
  });
});

describe('shortcut labels', () => {
  it('uses the platform key glyphs and ARIA names', () => {
    expect(getShortcutKeyLabels(true)).toBe(KBD_MAC_KEYS);
    expect(getShortcutKeyLabels(false)).toBe(KBD_PC_KEYS);
    expect(getCommandPaletteAriaShortcut(true)).toBe('Meta+K');
    expect(getCommandPaletteAriaShortcut(false)).toBe('Control+K');
  });
});
