// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { CommandPaletteRoot } from '@studio/components/CommandPalette';
import { CommandPaletteTrigger } from '@studio/components/CommandPalette/CommandPaletteTrigger';
import { OPEN_PALETTE_COMMAND_ID } from '@studio/components/CommandPalette/shortcuts';
import { renderRoute, screen, waitFor } from '@studio/tests/util/render';
import { SHORTCUT_OVERRIDES_KEY, SINGLE_KEY_SHORTCUTS_KEY } from '@studio/util/localStorage';

const findTrigger = () => {
  const element = (
    <CommandPaletteRoot>
      <CommandPaletteTrigger />
    </CommandPaletteRoot>
  );
  renderRoute(element, {
    history: '/workspaces/test-workspace/jobs',
    routes: [{ path: '/workspaces/:workspace/*', element }],
  });
  return screen.findByRole('button', { name: 'Search or jump to anything' });
};

describe('CommandPaletteTrigger', () => {
  beforeEach(() => {
    window.localStorage.clear();
    window.localStorage.setItem(
      SHORTCUT_OVERRIDES_KEY,
      JSON.stringify({ [OPEN_PALETTE_COMMAND_ID]: ['p'] })
    );
  });

  it('shows a remapped plain-key shortcut while single-key shortcuts are on', async () => {
    const button = await findTrigger();
    await waitFor(() => expect(button).toHaveAttribute('aria-keyshortcuts', 'P'));
  });

  it('hides a remapped plain-key shortcut once single-key shortcuts are off', async () => {
    window.localStorage.setItem(SINGLE_KEY_SHORTCUTS_KEY, 'false');
    const button = await findTrigger();
    await waitFor(() => expect(button).not.toHaveAttribute('aria-keyshortcuts'));
    expect(button.querySelector('kbd')).toBeNull();
  });
});
