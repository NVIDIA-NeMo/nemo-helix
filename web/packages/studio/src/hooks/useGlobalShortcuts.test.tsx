// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import {
  GO_TO_SEQUENCE_TIMEOUT_MS,
  type GlobalShortcutOptions,
  useGlobalShortcuts,
} from '@studio/hooks/useGlobalShortcuts';
import { isApplePlatform } from '@studio/util/keyboard';
import { fireEvent, renderHook } from '@testing-library/react';

const JOBS = '/workspaces/test-workspace/jobs';

const paletteChord = (): KeyboardEventInit =>
  isApplePlatform() ? { key: 'k', metaKey: true } : { key: 'k', ctrlKey: true };

const setup = (overrides: Partial<GlobalShortcutOptions> = {}) => {
  const options = {
    enabled: true,
    onTogglePalette: vi.fn(),
    onShowShortcuts: vi.fn(),
    goToTargets: new Map([['j', JOBS]]),
    onGoTo: vi.fn(),
    ...overrides,
  };
  const { unmount } = renderHook(() => useGlobalShortcuts(options));
  return { ...options, unmount };
};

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

const press = (key: string, target: Element = document.body) => fireEvent.keyDown(target, { key });

afterEach(() => {
  vi.restoreAllMocks();
});

describe('useGlobalShortcuts', () => {
  describe('command palette chord', () => {
    it('toggles the palette, even from a text field', () => {
      const { onTogglePalette } = setup();
      const field = append('input');

      const notPrevented = fireEvent.keyDown(field, paletteChord());

      expect(onTogglePalette).toHaveBeenCalledTimes(1);
      expect(notPrevented).toBe(false);
      field.remove();
    });

    it('does nothing while disabled', () => {
      const { onTogglePalette } = setup({ enabled: false });

      fireEvent.keyDown(document.body, paletteChord());

      expect(onTogglePalette).not.toHaveBeenCalled();
    });

    it('stops listening once unmounted', () => {
      const { onTogglePalette, unmount } = setup();
      unmount();

      fireEvent.keyDown(document.body, paletteChord());

      expect(onTogglePalette).not.toHaveBeenCalled();
    });
  });

  describe('? shows the shortcut list', () => {
    it('from the page', () => {
      const { onShowShortcuts } = setup();

      expect(press('?')).toBe(false);
      expect(onShowShortcuts).toHaveBeenCalledTimes(1);
    });

    it.each([
      ['an input', () => append('input')],
      ['a textarea', () => append('textarea')],
      ['a rich-text editor', () => append('div', { contenteditable: 'true' })],
      ['a menu', () => append('button', {}, append('div', { role: 'menu' }))],
      ['a dialog', () => append('button', {}, append('dialog'))],
    ])('but not from %s', (_where, makeTarget) => {
      const { onShowShortcuts } = setup();
      const target = makeTarget();

      expect(press('?', target)).toBe(true);
      expect(onShowShortcuts).not.toHaveBeenCalled();
      // eslint-disable-next-line testing-library/no-node-access
      target.closest('body > *')?.remove();
    });

    it('but not with Control held', () => {
      const { onShowShortcuts } = setup();

      fireEvent.keyDown(document.body, { key: '?', ctrlKey: true });

      expect(onShowShortcuts).not.toHaveBeenCalled();
    });
  });

  describe('g then a letter goes to a page', () => {
    it('opens the mapped page', () => {
      const { onGoTo } = setup();

      press('g');
      expect(press('j')).toBe(false);

      expect(onGoTo).toHaveBeenCalledWith(JOBS);
    });

    it('ignores a second key with no page', () => {
      const { onGoTo } = setup();

      press('g');
      press('x');
      press('j');

      expect(onGoTo).not.toHaveBeenCalled();
    });

    it('ignores the letter on its own', () => {
      const { onGoTo } = setup();

      press('j');

      expect(onGoTo).not.toHaveBeenCalled();
    });

    it('expires when the second key comes too late', () => {
      const now = vi.spyOn(Date, 'now').mockReturnValue(10_000);
      const { onGoTo } = setup();

      press('g');
      now.mockReturnValue(10_000 + GO_TO_SEQUENCE_TIMEOUT_MS + 1);
      press('j');

      expect(onGoTo).not.toHaveBeenCalled();
    });

    it('does not start a sequence from a text field', () => {
      const { onGoTo } = setup();
      const field = append('input');

      press('g', field);
      press('j');

      expect(onGoTo).not.toHaveBeenCalled();
      field.remove();
    });
  });

  describe('/ focuses the page search', () => {
    it('focuses the marked search field', () => {
      setup();
      const wrapper = append('span', { 'data-page-search': '' });
      const search = append('input', { type: 'text' }, wrapper);

      expect(press('/')).toBe(false);
      expect(search).toHaveFocus();
      wrapper.remove();
    });

    it('leaves the key alone when the page has no search field', () => {
      setup();

      expect(press('/')).toBe(true);
    });
  });
});
