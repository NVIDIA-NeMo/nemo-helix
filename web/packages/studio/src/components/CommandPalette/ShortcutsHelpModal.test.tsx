// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { CommandPaletteRoot } from '@studio/components/CommandPalette';
import { useRegisterCommands } from '@studio/components/CommandPalette/hooks';
import type { StudioCommand } from '@studio/components/CommandPalette/types';
import { act, fireEvent, renderRoute, screen, waitFor, within } from '@studio/tests/util/render';
import { SHORTCUT_OVERRIDES_KEY } from '@studio/util/localStorage';
import { useMemo, useState, type FC } from 'react';

const WORKSPACE = 'test-workspace';
const first = vi.fn();
const second = vi.fn();

const Probe: FC = () => {
  const commands = useMemo<StudioCommand[]>(
    () => [
      {
        id: 'test.first',
        title: 'First action',
        section: 'Actions',
        shortcut: ['x'],
        perform: first,
      },
      { id: 'test.second', title: 'Second action', section: 'Actions', perform: second },
    ],
    []
  );
  useRegisterCommands(commands);
  return <span>ready</span>;
};

/** A source whose command changes title when run, like the theme toggle. */
const Toggler: FC = () => {
  const [on, setOn] = useState(false);
  const commands = useMemo<StudioCommand[]>(
    () => [
      {
        id: 'test.toggle',
        title: on ? 'Turn off' : 'Turn on',
        section: 'Actions',
        shortcut: ['Control+t'],
        perform: () => setOn((value) => !value),
      },
    ],
    [on]
  );
  useRegisterCommands(commands);
  return null;
};

const openSheet = async ({ withToggler = false } = {}) => {
  const element = (
    <CommandPaletteRoot>
      {withToggler && <Toggler />}
      <Probe />
    </CommandPaletteRoot>
  );
  renderRoute(element, {
    history: `/workspaces/${WORKSPACE}/jobs`,
    routes: [{ path: '/workspaces/:workspace/*', element }],
  });
  await screen.findByText('ready');
  if (withToggler) {
    fireEvent.keyDown(document.body, { key: 't', ctrlKey: true });
  }
  fireEvent.keyDown(document.body, { key: '?', shiftKey: true });
  return screen.findByRole('dialog', { name: 'Keyboard shortcuts' });
};

const row = (id: string) => screen.getByTestId(`shortcut-${id}`);

const storedOverrides = () =>
  JSON.parse(window.localStorage.getItem(SHORTCUT_OVERRIDES_KEY) ?? '{}') as Record<
    string,
    unknown
  >;

describe('ShortcutsHelpModal', () => {
  beforeEach(() => {
    window.localStorage.clear();
    first.mockClear();
    second.mockClear();
  });

  it('keeps a row in place when its command changes', async () => {
    const dialog = await openSheet({ withToggler: true });
    const ids = within(dialog)
      .getAllByTestId(/^shortcut-test\./)
      .map((el) => el.dataset.testid);
    expect(within(row('test.toggle')).getByText('Turn off')).toBeVisible();
    expect(ids).toEqual(['shortcut-test.toggle', 'shortcut-test.first', 'shortcut-test.second']);
  });

  it('names each button by what its shortcut does', async () => {
    const dialog = await openSheet();
    expect(
      within(dialog).getByRole('button', { name: 'Modify shortcut for navigating to Dashboard' })
    ).toBeVisible();
    expect(
      within(row('test.first')).getByRole('button', { name: 'Modify shortcut for First action' })
    ).toBeVisible();
    expect(
      within(row('help.shortcuts')).getByRole('button', {
        name: 'Modify shortcut to show keyboard shortcuts',
      })
    ).toBeVisible();
  });

  it('records a chord for a command that had no shortcut', async () => {
    await openSheet();
    fireEvent.click(within(row('test.second')).getByRole('button', { name: /Modify shortcut/ }));
    expect(within(row('test.second')).getByText(/Press keys/)).toBeVisible();

    fireEvent.keyDown(window, { key: 'y', ctrlKey: true });

    await waitFor(() => expect(storedOverrides()).toEqual({ 'test.second': ['Control+y'] }));
    expect(
      within(row('test.second')).getByRole('button', { name: /Reset shortcut/ })
    ).toBeVisible();
  });

  it('refuses a shortcut that overlaps another command', async () => {
    await openSheet();
    fireEvent.click(within(row('test.second')).getByRole('button', { name: /Modify shortcut/ }));
    vi.useFakeTimers({ shouldAdvanceTime: true });
    try {
      fireEvent.keyDown(window, { key: 'x' });
      // A plain key waits for an optional second key before finishing.
      act(() => {
        vi.advanceTimersByTime(1100);
      });
    } finally {
      vi.useRealTimers();
    }
    await waitFor(() =>
      expect(screen.getByRole('status')).toHaveTextContent(/overlaps with "First action"/)
    );
    expect(storedOverrides()).toEqual({});
  });

  it('keeps the status region mounted, so the warning is announced', async () => {
    const dialog = await openSheet();
    expect(within(dialog).getByRole('status')).toBeEmptyDOMElement();
  });

  it('refuses to reset onto a default another command has taken', async () => {
    window.localStorage.setItem(
      SHORTCUT_OVERRIDES_KEY,
      JSON.stringify({ 'test.first': null, 'test.second': ['x'] })
    );
    await openSheet();
    fireEvent.click(within(row('test.first')).getByRole('button', { name: /Reset shortcut/ }));
    await waitFor(() =>
      expect(screen.getByRole('status')).toHaveTextContent(/overlaps with "Second action"/)
    );
    expect(storedOverrides()).toEqual({ 'test.first': null, 'test.second': ['x'] });
  });

  it('stops a pending recording when every shortcut is reset', async () => {
    window.localStorage.setItem(SHORTCUT_OVERRIDES_KEY, JSON.stringify({ 'test.first': null }));
    const dialog = await openSheet();
    fireEvent.click(within(row('test.second')).getByRole('button', { name: /Modify shortcut/ }));
    vi.useFakeTimers({ shouldAdvanceTime: true });
    try {
      // A plain key waits for a second one, so this would save when the timer fires.
      fireEvent.keyDown(window, { key: 'q' });
      fireEvent.click(within(dialog).getByRole('button', { name: 'Reset all shortcuts' }));
      act(() => {
        vi.advanceTimersByTime(1100);
      });
    } finally {
      vi.useRealTimers();
    }
    await waitFor(() => expect(storedOverrides()).toEqual({}));
    expect(within(row('test.second')).getByText('Not set')).toBeVisible();
  });

  it('cancels recording on Escape without closing the sheet', async () => {
    const dialog = await openSheet();
    fireEvent.click(within(row('test.first')).getByRole('button', { name: /Modify shortcut/ }));
    fireEvent.keyDown(window, { key: 'Escape' });
    await waitFor(() =>
      expect(within(row('test.first')).queryByText(/Press keys/)).not.toBeInTheDocument()
    );
    expect(dialog).toBeVisible();
    expect(storedOverrides()).toEqual({});
  });

  it('clears and resets a default shortcut', async () => {
    await openSheet();
    fireEvent.click(within(row('test.first')).getByRole('button', { name: /Clear shortcut/ }));
    await waitFor(() => expect(storedOverrides()).toEqual({ 'test.first': null }));
    expect(within(row('test.first')).getByText('Not set')).toBeVisible();

    fireEvent.click(within(row('test.first')).getByRole('button', { name: /Reset shortcut/ }));
    await waitFor(() => expect(storedOverrides()).toEqual({}));
  });
});
