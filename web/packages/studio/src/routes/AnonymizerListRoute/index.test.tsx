// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { usePageCommands } from '@studio/components/CommandPalette/pageCommands';
import { ROUTES } from '@studio/constants/routes';
import { AnonymizerListRoute } from '@studio/routes/AnonymizerListRoute';
import { renderRoute } from '@studio/tests/util/render';
import { act, screen } from '@testing-library/react';

vi.mock('@studio/components/CommandPalette/pageCommands', () => ({ usePageCommands: vi.fn() }));
vi.mock('@studio/components/dataViews/AnonymizerJobsDataView', () => ({
  AnonymizerJobsDataView: () => <div data-testid="jobs-data-view" />,
}));

describe('AnonymizerListRoute', () => {
  it('offers the create command, which opens the same page as the header button', async () => {
    const Route = AnonymizerListRoute!;
    renderRoute(undefined, {
      history: '/workspaces/default/anonymizer',
      routes: [
        { path: ROUTES.workspace.anonymizer, element: <Route /> },
        { path: ROUTES.workspace.anonymizerNew, element: <div>New job page</div> },
      ],
    });

    expect(await screen.findByTestId('jobs-data-view')).toBeInTheDocument();
    const actions = vi.mocked(usePageCommands).mock.lastCall?.[0] ?? [];
    expect(actions.filter((a) => a.enabled !== false).map((a) => a.id)).toEqual(['create']);
    expect(actions[0].title).toBe('Anonymize data');

    act(() => {
      actions.find((a) => a.id === 'create')!.perform();
    });
    expect(await screen.findByText('New job page')).toBeInTheDocument();
  });
});
