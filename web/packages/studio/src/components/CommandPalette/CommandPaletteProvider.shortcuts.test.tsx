// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { suppressConsoleError } from '@nemo/testing/utils/suppress-console';
import { COMMAND_PALETTE_SEARCH_LABEL } from '@studio/components/CommandPalette/CommandPalette';
import { CommandPaletteProvider } from '@studio/components/CommandPalette/CommandPaletteProvider';
import { LOCATION_DISPLAY_TEST_ID } from '@studio/tests/util/constants';
import { LocationDisplay } from '@studio/tests/util/LocationDisplay';
import { renderRoute, screen } from '@studio/tests/util/render';
import { isApplePlatform } from '@studio/util/keyboard';
import userEvent from '@testing-library/user-event';

const WS = 'test-workspace';
const SHORTCUTS = { name: 'Keyboard Shortcuts' };

const setupWorkspace = () => {
  const element = (
    <CommandPaletteProvider workspace={WS}>
      <input aria-label="Notes" />
      <LocationDisplay />
    </CommandPaletteProvider>
  );
  renderRoute(element, {
    history: `/workspaces/${WS}/dashboard`,
    routes: [{ path: '/workspaces/:workspace/*', element }],
  });
  return userEvent.setup();
};

const location = () => screen.getByTestId(LOCATION_DISPLAY_TEST_ID);

describe('CommandPaletteProvider keyboard shortcuts', () => {
  it('opens the shortcut list with ?', async () => {
    const user = setupWorkspace();

    await user.keyboard('?');

    expect(await screen.findByRole('dialog', SHORTCUTS)).toBeInTheDocument();
  });

  it('goes to Jobs with g then j', async () => {
    const user = setupWorkspace();

    await user.keyboard('gj');

    expect(location()).toHaveTextContent(`/workspaces/${WS}/jobs`);
  });

  it('leaves single-key shortcuts alone while typing in a field', async () => {
    const user = setupWorkspace();
    const notes = screen.getByRole('textbox', { name: 'Notes' });

    await user.type(notes, 'gj?');

    expect(notes).toHaveValue('gj?');
    expect(location()).toHaveTextContent(`/workspaces/${WS}/dashboard`);
    expect(screen.queryByRole('dialog', SHORTCUTS)).not.toBeInTheDocument();
  });

  it('offers the shortcut list from the palette', async () => {
    // The palette closing while the shortcut dialog opens, in one key press, logs a ModalDialog
    // ref update and a suspension outside user-event's act scope.
    suppressConsoleError('was not wrapped in act', 'suspended inside an `act` scope');
    const user = setupWorkspace();
    await user.keyboard(isApplePlatform() ? '{Meta>}k{/Meta}' : '{Control>}k{/Control}');
    const search = await screen.findByRole('combobox', { name: COMMAND_PALETTE_SEARCH_LABEL });

    await user.type(search, 'shortcuts');
    await user.keyboard('{Enter}');

    expect(await screen.findByRole('dialog', SHORTCUTS)).toBeInTheDocument();
  });
});
