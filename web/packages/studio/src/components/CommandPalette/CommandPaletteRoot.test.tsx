// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { CommandPaletteRoot } from '@studio/components/CommandPalette';
import { useRegisterCommands } from '@studio/components/CommandPalette/hooks';
import type { StudioCommand } from '@studio/components/CommandPalette/types';
import { getWorkspaceDashboardRoute } from '@studio/routes/utils';
import { LOCATION_DISPLAY_TEST_ID } from '@studio/tests/util/constants';
import { LocationDisplay } from '@studio/tests/util/LocationDisplay';
import { act, fireEvent, renderRoute, screen, waitFor, within } from '@studio/tests/util/render';
import { SINGLE_KEY_SHORTCUTS_KEY } from '@studio/util/localStorage';
import { useMemo, type FC } from 'react';

const WORKSPACE = 'test-workspace';
const perform = vi.fn();

const Probe: FC = () => {
  const commands = useMemo<StudioCommand[]>(
    () => [
      { id: 'test.chord', title: 'Do the thing', section: 'Actions', shortcut: ['x'], perform },
    ],
    []
  );
  useRegisterCommands(commands);
  return (
    <>
      <input aria-label="Search field" />
      <LocationDisplay />
    </>
  );
};

const renderPalette = () => {
  const element = (
    <CommandPaletteRoot>
      <Probe />
    </CommandPaletteRoot>
  );
  return renderRoute(element, {
    history: `/workspaces/${WORKSPACE}/jobs`,
    routes: [{ path: '/workspaces/:workspace/*', element }],
  });
};

const press = (init: KeyboardEventInit, target: Element = document.body) =>
  fireEvent.keyDown(target, init);

const location = () => screen.getByTestId(LOCATION_DISPLAY_TEST_ID).textContent;

describe('CommandPaletteRoot', () => {
  beforeEach(() => {
    perform.mockClear();
    window.localStorage.clear();
  });

  it('runs a registered command from its shortcut', async () => {
    renderPalette();
    await waitFor(() => {
      press({ key: 'x' });
      expect(perform).toHaveBeenCalledTimes(1);
    });
  });

  it('ignores plain-key shortcuts while typing in a field', async () => {
    renderPalette();
    const input = await screen.findByRole('textbox', { name: 'Search field' });
    press({ key: 'x' }, input);
    expect(perform).not.toHaveBeenCalled();
  });

  it('navigates with a g-sequence built from the side nav', async () => {
    renderPalette();
    await waitFor(() => {
      press({ key: 'g' });
      press({ key: 'd' });
      expect(location()).toBe(getWorkspaceDashboardRoute(WORKSPACE));
    });
  });

  it('drops a pending sequence after the timeout', async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    try {
      renderPalette();
      await waitFor(() => expect(location()).toBe(`/workspaces/${WORKSPACE}/jobs`));
      press({ key: 'g' });
      act(() => {
        vi.advanceTimersByTime(1500);
      });
      press({ key: 'd' });
      expect(location()).toBe(`/workspaces/${WORKSPACE}/jobs`);
    } finally {
      vi.useRealTimers();
    }
  });

  it('honors the single-key opt-out', async () => {
    window.localStorage.setItem(SINGLE_KEY_SHORTCUTS_KEY, 'false');
    renderPalette();
    await screen.findByTestId(LOCATION_DISPLAY_TEST_ID);
    press({ key: 'x' });
    expect(perform).not.toHaveBeenCalled();
  });

  it('shows turned-off shortcuts as off, in the sheet and the palette', async () => {
    window.localStorage.setItem(SINGLE_KEY_SHORTCUTS_KEY, 'false');
    renderPalette();
    await screen.findByTestId(LOCATION_DISPLAY_TEST_ID);

    press({ key: 'k', ctrlKey: true });
    const option = await screen.findByRole('option', { name: /Do the thing/ });
    expect(option).not.toHaveAttribute('aria-keyshortcuts');
    expect(within(option).queryByText('X')).not.toBeInTheDocument();
    press({ key: 'k', ctrlKey: true });
    await waitFor(() => expect(screen.queryByRole('option')).not.toBeInTheDocument());

    // `?` is single-key too, so the sheet is opened from the palette instead.
    press({ key: 'k', ctrlKey: true });
    fireEvent.click(await screen.findByRole('option', { name: /Keyboard shortcuts/ }));
    await screen.findByRole('dialog', { name: 'Keyboard shortcuts' });
    const row = screen.getByTestId('shortcut-test.chord');
    expect(row).toHaveAttribute('data-off', 'true');
    expect(within(row).getByText('(off)')).toHaveClass('sr-only');
    // The palette opener keeps working, so it is not marked.
    expect(screen.getByTestId('shortcut-palette.toggle')).not.toHaveAttribute('data-off');

    fireEvent.click(screen.getByRole('switch', { name: 'Single-key shortcuts' }));
    await waitFor(() => expect(row).not.toHaveAttribute('data-off'));
    expect(within(row).queryByText('(off)')).not.toBeInTheDocument();
  });

  it('opens the palette with Mod+K, even from a field, and runs the chosen command', async () => {
    renderPalette();
    const input = await screen.findByRole('textbox', { name: 'Search field' });
    press({ key: 'k', ctrlKey: true }, input);

    const option = await screen.findByRole('option', { name: /Do the thing/ });
    // The opener is shortcut-only, so it stays out of its own list.
    expect(screen.queryByRole('option', { name: /Open command palette/ })).not.toBeInTheDocument();
    fireEvent.click(option);
    expect(perform).toHaveBeenCalledTimes(1);
    await waitFor(() =>
      expect(screen.queryByRole('option', { name: /Do the thing/ })).not.toBeInTheDocument()
    );
  });
});
