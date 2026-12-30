// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { ROUTES } from '@studio/constants/routes';
import { workspace1 } from '@studio/mocks/entity-store/projects';
import { PluginContext } from '@studio/plugins/PluginContext';
import { AgentsListRoute } from '@studio/routes/agents/AgentsListRoute';
import type { NewAgentTab } from '@studio/routes/agents/AgentsListRoute/NewAgentModal/type';
import { getAgentsListRoute, getNewAgentRoute } from '@studio/routes/utils';
import { LOCATION_DISPLAY_TEST_ID } from '@studio/tests/util/constants';
import { LocationDisplay } from '@studio/tests/util/LocationDisplay';
import { mockFeatureFlags } from '@studio/tests/util/mockFeatureFlags';
import { renderRoute, screen, waitFor } from '@studio/tests/util/render';
import { within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { Link } from 'react-router';

beforeEach(() => {
  mockFeatureFlags({ gitAgentsEnabled: true });
});

const workspace = workspace1.workspace;

const renderAgentsList = (history: string) =>
  renderRoute(undefined, {
    history,
    routes: [
      { path: ROUTES.workspace.agentsList, element: <AgentsListRoute /> },
      { path: ROUTES.workspace.agentsNew, element: <AgentsListRoute isNew /> },
    ].map(({ path, element }) => ({
      path,
      element: (
        <PluginContext.Provider
          value={{
            plugins: [],
            installedNames: new Set(['agents']),
            isLoaded: true,
            isError: false,
          }}
        >
          {element}
          <LocationDisplay />
          <Link to={getNewAgentRoute(workspace, 'git')}>Import link</Link>
        </PluginContext.Provider>
      ),
    })),
  });

describe('AgentsListRoute register deep link', () => {
  it('opens the register modal on the requested tab, and closes back to the list', async () => {
    const user = userEvent.setup();
    renderAgentsList(getNewAgentRoute(workspace, 'git'));

    const dialog = await screen.findByRole('dialog', { name: /Register an agent/ });

    expect(
      within(dialog).getByRole('tab', { name: 'Register from Git', selected: true })
    ).toBeInTheDocument();

    await user.click(within(dialog).getByRole('button', { name: 'Cancel' }));
    await waitFor(() =>
      expect(screen.getByTestId(LOCATION_DISPLAY_TEST_ID)).toHaveTextContent(
        new RegExp(`^${getAgentsListRoute(workspace)}$`)
      )
    );
  });

  it('opens Register Agent on the upload tab after a deep-linked open is closed', async () => {
    const user = userEvent.setup();
    renderAgentsList(getNewAgentRoute(workspace, 'git'));

    const dialog = await screen.findByRole('dialog', { name: /Register an agent/ });
    await user.click(within(dialog).getByRole('button', { name: 'Cancel' }));
    await waitFor(() =>
      expect(screen.queryByRole('dialog', { name: /Register an agent/ })).not.toBeInTheDocument()
    );

    await user.click(screen.getByRole('button', { name: 'Register Agent' }));

    const reopened = await screen.findByRole('dialog', { name: /Register an agent/ });
    expect(
      within(reopened).getByRole('tab', { name: 'Register with code upload', selected: true })
    ).toBeInTheDocument();
  });

  it.each([
    ['a new link', `${getNewAgentRoute(workspace, 'git')}&view=grid`],
    ['an old ?register= link', `${getAgentsListRoute(workspace)}?register=git&view=grid`],
  ])('keeps other search params when it closes after %s', async (_, url) => {
    const user = userEvent.setup();
    renderAgentsList(url);

    const dialog = await screen.findByRole('dialog', { name: /Register an agent/ });
    await user.click(within(dialog).getByRole('button', { name: 'Cancel' }));
    await waitFor(() =>
      expect(screen.getByTestId(LOCATION_DISPLAY_TEST_ID)).toHaveTextContent(
        `${getAgentsListRoute(workspace)}?view=grid`
      )
    );
  });

  it('opens on the requested tab when the link is followed from the agents list', async () => {
    const user = userEvent.setup();
    renderAgentsList(getAgentsListRoute(workspace));

    await user.click(await screen.findByRole('link', { name: 'Import link' }));

    const dialog = await screen.findByRole('dialog', { name: /Register an agent/ });
    expect(
      within(dialog).getByRole('tab', { name: 'Register from Git', selected: true })
    ).toBeInTheDocument();
  });

  it('falls back to the upload tab for a method it does not know', async () => {
    renderAgentsList(getNewAgentRoute(workspace, 'nonsense' as NewAgentTab));

    const dialog = await screen.findByRole('dialog', { name: /Register an agent/ });
    expect(
      within(dialog).getByRole('tab', { name: 'Register with code upload', selected: true })
    ).toBeInTheDocument();
  });

  it('opens the register modal from an old ?register= link', async () => {
    renderAgentsList(`${getAgentsListRoute(workspace)}?register=git`);

    const dialog = await screen.findByRole('dialog', { name: /Register an agent/ });
    expect(
      within(dialog).getByRole('tab', { name: 'Register from Git', selected: true })
    ).toBeInTheDocument();
    expect(screen.getByTestId(LOCATION_DISPLAY_TEST_ID)).toHaveTextContent(
      getNewAgentRoute(workspace, 'git')
    );
  });

  it('ignores an old ?register= link with a method it does not know', async () => {
    renderAgentsList(`${getAgentsListRoute(workspace)}?register=nonsense`);

    expect(await screen.findByRole('button', { name: 'Register Agent' })).toBeInTheDocument();
    expect(screen.queryByRole('dialog', { name: /Register an agent/ })).not.toBeInTheDocument();
  });
});
