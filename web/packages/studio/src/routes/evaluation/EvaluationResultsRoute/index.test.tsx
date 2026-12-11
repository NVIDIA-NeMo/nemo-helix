// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { usePageCommands } from '@studio/components/CommandPalette/pageCommands';
import { ROUTES } from '@studio/constants/routes';
import { EvaluationResultsRoute } from '@studio/routes/evaluation/EvaluationResultsRoute';
import { getEvaluationResultsRoute } from '@studio/routes/utils';
import { renderRoute, screen } from '@studio/tests/util/render';
import { act } from '@testing-library/react';

vi.mock('@studio/components/CommandPalette/pageCommands', () => ({ usePageCommands: vi.fn() }));
vi.mock('@studio/components/dataViews/EvaluationResultsDataView', () => ({
  EvaluationResultsDataView: () => <div>results table</div>,
}));

describe('EvaluationResultsRoute', () => {
  it('offers running an evaluation from the command palette', async () => {
    renderRoute(undefined, {
      history: getEvaluationResultsRoute('default'),
      routes: [
        { path: ROUTES.workspace.evaluationResults, element: <EvaluationResultsRoute /> },
        { path: ROUTES.workspace.evaluationNew, element: <div>new evaluation</div> },
      ],
    });
    await screen.findByText('results table');

    const actions = vi.mocked(usePageCommands).mock.lastCall?.[0] ?? [];
    expect(actions.filter((a) => a.enabled !== false).map((a) => a.id)).toEqual(['create']);
    act(() => {
      actions.find((a) => a.id === 'create')!.perform();
    });
    expect(await screen.findByText('new evaluation')).toBeInTheDocument();
  });
});
