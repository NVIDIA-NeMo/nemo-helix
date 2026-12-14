// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { usePageCommands } from '@studio/components/CommandPalette/pageCommands';
import { ROUTES } from '@studio/constants/routes';
import { ExperimentRoute } from '@studio/routes/ExperimentRoute';
import { getExperimentRoute } from '@studio/routes/utils';
import { renderRoute, screen } from '@studio/tests/util/render';
import { act } from '@testing-library/react';

vi.mock('@studio/components/CommandPalette/pageCommands', () => ({ usePageCommands: vi.fn() }));

describe('ExperimentRoute', () => {
  it('opens the create modal from the command palette', async () => {
    renderRoute(undefined, {
      history: getExperimentRoute('default'),
      routes: [{ path: ROUTES.workspace.experiment, element: <ExperimentRoute /> }],
    });
    await screen.findByRole('button', { name: 'New experiment' });

    const actions = vi.mocked(usePageCommands).mock.lastCall?.[0] ?? [];
    expect(actions.filter((a) => a.enabled !== false).map((a) => a.id)).toEqual(['create']);
    act(() => actions.find((a) => a.id === 'create')!.perform());
    expect(await screen.findByRole('dialog')).toBeInTheDocument();
  });
});
