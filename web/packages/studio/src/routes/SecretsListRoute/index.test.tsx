// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { usePageCommands } from '@studio/components/CommandPalette/pageCommands';
import { CREATE_SHORTCUT } from '@studio/components/CommandPalette/shortcuts';
import { ROUTES } from '@studio/constants/routes';
import { SecretsListRoute } from '@studio/routes/SecretsListRoute';
import { act, renderRoute, screen } from '@studio/tests/util/render';

vi.mock('@studio/components/CommandPalette/pageCommands', () => ({ usePageCommands: vi.fn() }));
vi.mock('@studio/components/dataViews/SecretsDataView', () => ({ SecretsDataView: () => null }));
vi.mock('@studio/routes/SecretsListRoute/CreateSecretModal', () => ({
  CreateSecretModal: ({ open }: { open: boolean }) =>
    open ? <div data-testid="create-secret-modal" /> : null,
}));

const renderPage = () =>
  renderRoute(undefined, {
    history: '/workspaces/default/secrets',
    routes: [{ path: ROUTES.workspace.secrets, element: <SecretsListRoute /> }],
  });

describe('SecretsListRoute', () => {
  it('offers Create secret in the palette, opening the create modal', async () => {
    renderPage();
    await screen.findByRole('button', { name: 'Create Secret' });

    const actions = vi.mocked(usePageCommands).mock.lastCall?.[0] ?? [];
    expect(actions.filter((a) => a.enabled !== false).map((a) => a.id)).toEqual(['create']);
    expect(actions[0].shortcut).toBe(CREATE_SHORTCUT);

    act(() => actions.find((a) => a.id === 'create')!.perform());

    expect(await screen.findByTestId('create-secret-modal')).toBeInTheDocument();
  });
});
