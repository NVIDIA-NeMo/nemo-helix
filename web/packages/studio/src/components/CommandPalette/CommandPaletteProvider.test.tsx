// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import {
  COMMAND_PALETTE_LABEL,
  COMMAND_PALETTE_SEARCH_LABEL,
} from '@studio/components/CommandPalette/CommandPalette';
import { CommandPaletteProvider } from '@studio/components/CommandPalette/CommandPaletteProvider';
import { CommandPaletteTrigger } from '@studio/components/Layouts/GlobalNav/components/CommandPaletteTrigger';
import { PluginContext } from '@studio/plugins/PluginContext';
import type { LoadedPlugin } from '@studio/plugins/types';
import { LOCATION_DISPLAY_TEST_ID } from '@studio/tests/util/constants';
import { LocationDisplay } from '@studio/tests/util/LocationDisplay';
import { renderRoute, screen, waitFor } from '@studio/tests/util/render';
import { isApplePlatform } from '@studio/util/keyboard';
import userEvent from '@testing-library/user-event';

vi.hoisted(() => {
  vi.stubEnv('VITE_FF_CUSTOMIZER_ENABLED', 'true');
  vi.stubEnv('VITE_FF_GUARDRAILS_ENABLED', 'false');
});

const WS = 'test-workspace';
const PALETTE = { name: COMMAND_PALETTE_LABEL };
const paletteChord = () => (isApplePlatform() ? '{Meta>}k{/Meta}' : '{Control>}k{/Control}');

const redTeam: LoadedPlugin = {
  name: 'red-team',
  Root: () => null,
  navItems: () => [
    {
      group: 'Safety',
      items: [
        { id: 'probes', iconName: 'shield', label: 'Probes', href: `/workspaces/${WS}/probes` },
      ],
    },
  ],
};

const setupPalette = ({
  disabled = false,
  plugins = [],
}: { disabled?: boolean; plugins?: LoadedPlugin[] } = {}) => {
  const element = (
    <PluginContext.Provider
      value={{
        plugins,
        installedNames: new Set(plugins.map((plugin) => plugin.name)),
        isLoaded: plugins.length > 0,
        isError: false,
      }}
    >
      <CommandPaletteProvider workspace={WS} disabled={disabled}>
        <input aria-label="Notes" />
        <CommandPaletteTrigger />
        <LocationDisplay />
      </CommandPaletteProvider>
    </PluginContext.Provider>
  );
  renderRoute(element, {
    history: `/workspaces/${WS}/dashboard`,
    routes: [{ path: '/workspaces/:workspace/*', element }],
  });
  return userEvent.setup();
};

const openPalette = async (user: ReturnType<typeof userEvent.setup>) => {
  await user.keyboard(paletteChord());
  await screen.findByRole('dialog', PALETTE);
  return screen.getByRole('combobox', { name: COMMAND_PALETTE_SEARCH_LABEL });
};

describe('CommandPaletteProvider', () => {
  it('opens with the shortcut even while typing in a field, and closes on a second press', async () => {
    const user = setupPalette();
    await user.click(screen.getByRole('textbox', { name: 'Notes' }));

    await user.keyboard(paletteChord());
    expect(await screen.findByRole('dialog', PALETTE)).toBeInTheDocument();

    await user.keyboard(paletteChord());
    await waitFor(() => expect(screen.queryByRole('dialog', PALETTE)).not.toBeInTheDocument());
  });

  it('opens from the app bar Search button', async () => {
    const user = setupPalette();

    await user.click(screen.getByRole('button', { name: 'Search' }));

    expect(await screen.findByRole('dialog', PALETTE)).toBeInTheDocument();
  });

  it('lists the side-nav pages and leaves out pages behind a disabled flag', async () => {
    const user = setupPalette();
    await openPalette(user);

    for (const name of ['Jobs', 'Model Catalog', 'Fine-tuning', 'Datasets', 'Settings']) {
      expect(screen.getByRole('option', { name: new RegExp(`^${name}`) })).toBeInTheDocument();
    }
    expect(screen.queryByRole('option', { name: /^Guardrails/ })).not.toBeInTheDocument();
  });

  it('lists plugin pages from the same nav config', async () => {
    const user = setupPalette({ plugins: [redTeam] });
    const search = await openPalette(user);

    await user.type(search, 'probes');

    expect(screen.getByRole('option', { name: /^Probes/ })).toBeInTheDocument();
  });

  it('offers create actions', async () => {
    const user = setupPalette();
    const search = await openPalette(user);

    await user.type(search, 'create');

    expect(screen.getByRole('option', { name: 'Create Dataset' })).toBeInTheDocument();
    expect(screen.getByRole('option', { name: 'Create Deployment' })).toBeInTheDocument();
  });

  it('goes to the picked page and closes', async () => {
    const user = setupPalette();
    const search = await openPalette(user);

    await user.type(search, 'jobs');
    await user.keyboard('{Enter}');

    expect(screen.getByTestId(LOCATION_DISPLAY_TEST_ID)).toHaveTextContent(
      `/workspaces/${WS}/jobs`
    );
    await waitFor(() => expect(screen.queryByRole('dialog', PALETTE)).not.toBeInTheDocument());
  });

  it('starts each opening with an empty search', async () => {
    const user = setupPalette();
    const search = await openPalette(user);
    await user.type(search, 'jobs');
    await user.keyboard(paletteChord());
    await waitFor(() => expect(screen.queryByRole('dialog', PALETTE)).not.toBeInTheDocument());

    const reopened = await openPalette(user);

    expect(reopened).toHaveValue('');
  });

  it('does nothing while disabled', async () => {
    const user = setupPalette({ disabled: true });

    await user.keyboard(paletteChord());

    expect(screen.queryByRole('dialog', PALETTE)).not.toBeInTheDocument();
    expect(screen.queryByRole('button', { name: 'Search' })).not.toBeInTheDocument();
  });
});
