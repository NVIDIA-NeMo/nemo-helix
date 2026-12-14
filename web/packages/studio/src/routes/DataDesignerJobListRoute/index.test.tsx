// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { usePageCommands } from '@studio/components/CommandPalette/pageCommands';
import { ROUTES } from '@studio/constants/routes';
import { DataDesignerJobListRoute } from '@studio/routes/DataDesignerJobListRoute';
import { renderRoute } from '@studio/tests/util/render';
import { act, screen } from '@testing-library/react';

vi.mock('@studio/components/CommandPalette/pageCommands', () => ({ usePageCommands: vi.fn() }));
vi.mock('@studio/components/dataViews/DataDesignerJobsDataView', () => ({
  DataDesignerJobsDataView: () => <div data-testid="jobs-data-view" />,
}));

describe('DataDesignerJobListRoute', () => {
  it('offers the create command, which opens the same page as the header button', async () => {
    renderRoute(undefined, {
      history: '/workspaces/default/data-designer',
      routes: [
        { path: ROUTES.workspace.dataDesignerJobList, element: <DataDesignerJobListRoute /> },
        { path: ROUTES.workspace.dataDesignerJobNew, element: <div>New job page</div> },
      ],
    });

    expect(await screen.findByTestId('jobs-data-view')).toBeInTheDocument();
    const actions = vi.mocked(usePageCommands).mock.lastCall?.[0] ?? [];
    expect(actions.filter((a) => a.enabled !== false).map((a) => a.id)).toEqual(['create']);
    expect(actions[0].title).toBe('New job');

    act(() => {
      actions.find((a) => a.id === 'create')!.perform();
    });
    expect(await screen.findByText('New job page')).toBeInTheDocument();
  });
});
