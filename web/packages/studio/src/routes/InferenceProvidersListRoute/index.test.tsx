// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { usePageCommands } from '@studio/components/CommandPalette/pageCommands';
import { CREATE_SHORTCUT } from '@studio/components/CommandPalette/shortcuts';
import { ROUTES } from '@studio/constants/routes';
import { InferenceProvidersListRoute } from '@studio/routes/InferenceProvidersListRoute';
import { act, renderRoute, screen } from '@studio/tests/util/render';

vi.mock('@studio/components/CommandPalette/pageCommands', () => ({ usePageCommands: vi.fn() }));
vi.mock('@studio/components/dataViews/InferenceProvidersDataView', () => ({
  InferenceProvidersDataView: () => null,
}));
vi.mock('@studio/routes/InferenceProvidersListRoute/CreateInferenceProviderSidePanel', () => ({
  CreateInferenceProviderSidePanel: ({ open }: { open: boolean }) =>
    open ? <div data-testid="create-provider-panel" /> : null,
}));

const renderPage = () =>
  renderRoute(undefined, {
    history: '/workspaces/default/inference-providers',
    routes: [
      { path: ROUTES.workspace.inferenceProviders, element: <InferenceProvidersListRoute /> },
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
});
