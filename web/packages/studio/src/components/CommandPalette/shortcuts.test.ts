// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import {
  ariaKeyShortcut,
  eventToStep,
  isEditableTarget,
  isInsideDialog,
  isSingleKeyShortcut,
  normalizeStep,
  shortcutsConflict,
  stepLabels,
} from '@studio/components/CommandPalette/shortcuts';

const key = (init: KeyboardEventInit) => new KeyboardEvent('keydown', init);

describe('normalizeStep / eventToStep', () => {
  it('maps Mod to Meta on Apple platforms and Control elsewhere', () => {
    expect(normalizeStep('Mod+K', true)).toBe(eventToStep(key({ key: 'k', metaKey: true })));
    expect(normalizeStep('Mod+K', false)).toBe(eventToStep(key({ key: 'k', ctrlKey: true })));
    expect(normalizeStep('Mod+K', false)).not.toBe(eventToStep(key({ key: 'k', metaKey: true })));
  });

  it('ignores the Shift folded into punctuation, so ? matches on any layout', () => {
    expect(normalizeStep('?', false)).toBe(eventToStep(key({ key: '?', shiftKey: true })));
  });

  it('keeps Shift significant for letters', () => {
    expect(normalizeStep('g', false)).toBe(eventToStep(key({ key: 'g' })));
    expect(normalizeStep('g', false)).not.toBe(eventToStep(key({ key: 'G', shiftKey: true })));
    expect(normalizeStep('Shift+G', false)).toBe(eventToStep(key({ key: 'G', shiftKey: true })));
  });

  it('rejects extra modifiers', () => {
    expect(normalizeStep('g', false)).not.toBe(eventToStep(key({ key: 'g', ctrlKey: true })));
  });

  it.each([
    ['+', key({ key: '+', shiftKey: true })],
    ['Control++', key({ key: '+', ctrlKey: true })],
    ['Control+Alt+K', key({ key: 'k', ctrlKey: true, altKey: true })],
  ])('parses %s, including + as the key', (step, event) => {
    expect(normalizeStep(step, false)).toBe(eventToStep(event));
  });

  it('returns null for a bare modifier press', () => {
    expect(eventToStep(key({ key: 'Meta', metaKey: true }))).toBeNull();
  });
});

describe('isSingleKeyShortcut', () => {
  it.each([
    [['?'], true],
    [['g', 'd'], true],
    [['Shift+G'], true],
    [['Mod+K'], false],
    [['Alt+N'], false],
  ])('%j → %s', (shortcut, expected) => {
    expect(isSingleKeyShortcut(shortcut)).toBe(expected);
  });
});

describe('labels', () => {
  it('uses platform keycaps', () => {
    expect(stepLabels('Mod+K', true)).toEqual(['⌘', 'K']);
    expect(stepLabels('Mod+K', false)).toEqual(['Ctrl', 'K']);
    expect(stepLabels('?', false)).toEqual(['?']);
  });

  it('names single-step shortcuts for aria-keyshortcuts and skips sequences', () => {
    expect(ariaKeyShortcut(['Mod+K'], true)).toBe('Meta+K');
    expect(ariaKeyShortcut(['Mod+K'], false)).toBe('Control+K');
    expect(ariaKeyShortcut(['g', 'd'], false)).toBeUndefined();
    expect(ariaKeyShortcut(['Control++'], false)).toBe('Control+Plus');
    expect(stepLabels('Control++', false)).toEqual(['Ctrl', '+']);
  });
});

describe('focus guards', () => {
  afterEach(() => {
    document.body.innerHTML = '';
  });

  it('treats text fields and rich text as editable, but not checkboxes or buttons', () => {
    document.body.innerHTML = `
      <input id="text" />
      <input id="check" type="checkbox" />
      <textarea id="area"></textarea>
      <div contenteditable="true"><span id="rich">x</span></div>
      <button id="btn">b</button>`;
    const byId = (id: string) => document.getElementById(id) as Element;
    expect(isEditableTarget(byId('text'))).toBe(true);
    expect(isEditableTarget(byId('area'))).toBe(true);
    expect(isEditableTarget(byId('rich'))).toBe(true);
    expect(isEditableTarget(byId('check'))).toBe(false);
    expect(isEditableTarget(byId('btn'))).toBe(false);
  });

  it('detects focus inside a dialog', () => {
    document.body.innerHTML = `<div role="dialog"><button id="in">x</button></div><button id="out">y</button>`;
    expect(isInsideDialog(document.getElementById('in') as Element)).toBe(true);
    expect(isInsideDialog(document.getElementById('out') as Element)).toBe(false);
  });
});

describe('shortcutsConflict', () => {
  it('flags identical shortcuts and a key that starts another sequence', () => {
    expect(shortcutsConflict(['Mod+K'], ['Control+k'], false)).toBe(true);
    expect(shortcutsConflict(['g'], ['g', 'd'], false)).toBe(true);
    expect(shortcutsConflict(['g', 'd'], ['g'], false)).toBe(true);
  });

  it('allows siblings that only share a prefix key', () => {
    expect(shortcutsConflict(['g', 'd'], ['g', 'a'], false)).toBe(false);
    expect(shortcutsConflict(['Mod+K'], ['k'], false)).toBe(false);
  });
});
