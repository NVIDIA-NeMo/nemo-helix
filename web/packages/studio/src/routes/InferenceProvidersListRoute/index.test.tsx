// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { usePageCommands } from '@studio/components/CommandPalette/pageCommands';
import { CREATE_SHORTCUT } from '@studio/components/CommandPalette/shortcuts';
import { ROUTES } from '@studio/constants/routes';
import { InferenceProvidersListRoute } from '@studio/routes/InferenceProvidersListRoute';
import {
  getWorkspaceInferenceProvidersRoute,
  getWorkspaceNewInferenceProviderRoute,
} from '@studio/routes/utils';
import { act, renderRoute, screen, waitFor } from '@studio/tests/util/render';
import userEvent from '@testing-library/user-event';

vi.mock('@studio/components/CommandPalette/pageCommands', () => ({ usePageCommands: vi.fn() }));
vi.mock('@studio/components/dataViews/InferenceProvidersDataView', () => ({
  InferenceProvidersDataView: () => null,
}));
vi.mock('@studio/routes/InferenceProvidersListRoute/CreateInferenceProviderSidePanel', () => ({
  CreateInferenceProviderSidePanel: ({
    open,
    onClose,
    defaultPreset,
  }: {
    open: boolean;
    onClose: () => void;
    defaultPreset?: string;
  }) =>
    open ? (
      <button data-testid="create-provider-panel" onClick={onClose}>
        {defaultPreset}
      </button>
    ) : null,
}));

const renderPage = (history = getWorkspaceInferenceProvidersRoute('default')) =>
  renderRoute(undefined, {
    history,
    routes: [
      { path: ROUTES.workspace.inferenceProviders, element: <InferenceProvidersListRoute /> },
      {
        path: ROUTES.workspace.inferenceProvidersNew,
        element: <InferenceProvidersListRoute isNew />,
      },
    ],
  });

describe('InferenceProvidersListRoute', () => {
  it('offers Add provider in the palette, opening the create panel', async () => {
    renderPage();
    await screen.findByRole('button', { name: 'Add Provider' });

    const actions = vi.mocked(usePageCommands).mock.lastCall?.[0] ?? [];
    expect(actions.filter((a) => a.enabled !== false).map((a) => a.id)).toEqual(['create']);
    expect(actions[0].shortcut).toBe(CREATE_SHORTCUT);

    act(() => actions.find((a) => a.id === 'create')!.perform());

    expect(await screen.findByTestId('create-provider-panel')).toBeInTheDocument();
  });

  it('opens the panel on the preset from its own URL, and closes back to the list', async () => {
    const user = userEvent.setup();
    renderPage(getWorkspaceNewInferenceProviderRoute('default', { preset: 'build' }));

    const panel = await screen.findByTestId('create-provider-panel');
    expect(panel).toHaveTextContent('build');

    await user.click(panel);

    await waitFor(() =>
      expect(screen.queryByTestId('create-provider-panel')).not.toBeInTheDocument()
    );
    expect(screen.getByRole('button', { name: 'Add Provider' })).toBeInTheDocument();
  });

  it.each([
    ['?create=true&preset=build', 'build'],
    ['?create=true', ''],
  ])('opens the panel from an old %s link', async (search, preset) => {
    renderPage(`${getWorkspaceInferenceProvidersRoute('default')}${search}`);

    expect((await screen.findByTestId('create-provider-panel')).textContent).toBe(preset);
  });
});
