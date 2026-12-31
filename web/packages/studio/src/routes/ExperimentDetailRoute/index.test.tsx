// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { getCompassGetInsightQueryKey } from '@nemo/sdk/generated/compass/compass-insights';
import {
  getCompareEvaluationsQueryKey,
  getListEvaluationsQueryKey,
} from '@nemo/sdk/generated/platform/evaluations';
import { getGetExperimentQueryKey } from '@nemo/sdk/generated/platform/experiments';
import type { ExperimentResponse } from '@nemo/sdk/generated/platform/schema';
import { usePageCommands } from '@studio/components/CommandPalette/pageCommands';
import { ROUTES } from '@studio/constants/routes';
import { mockApiUrl } from '@studio/mocks/mockApiUrl';
import { server } from '@studio/mocks/node';
import { ExperimentDetailRoute } from '@studio/routes/ExperimentDetailRoute';
import { renderRoute, screen } from '@studio/tests/util/render';
import { act, waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { http, HttpResponse } from 'msw';

vi.hoisted(() => {
  vi.stubEnv('VITE_FF_OPTIMIZER_ENABLED', 'false');
});

vi.mock('@studio/components/CommandPalette/pageCommands', () => ({ usePageCommands: vi.fn() }));

const pageActions = () => vi.mocked(usePageCommands).mock.lastCall?.[0] ?? [];

const WORKSPACE = 'test-workspace';
const GROUP_NAME = 'test-group';

const group = {
  id: 'group-id',
  name: GROUP_NAME,
  workspace: WORKSPACE,
  description: 'Editable group description',
  summary: 'Generated group summary',
  insight_id: 'insight-id',
  default_sort: '-created_at',
  evaluation_count: 0,
} satisfies Partial<ExperimentResponse>;

const mockGroup = (overrides?: Partial<ExperimentResponse>, evaluations: object[] = []) => {
  const insightRequest = vi.fn();
  server.use(
    http.get(mockApiUrl(getGetExperimentQueryKey, ':workspace', ':name'), () =>
      HttpResponse.json({ ...group, ...overrides })
    ),
    http.get(mockApiUrl(getListEvaluationsQueryKey, ':workspace'), () =>
      HttpResponse.json({
        data: evaluations,
        pagination: {
          page: 1,
          page_size: 25,
          current_page_size: evaluations.length,
          total_pages: evaluations.length ? 1 : 0,
          total_results: evaluations.length,
        },
      })
    ),
    http.get(mockApiUrl(getCompassGetInsightQueryKey, ':workspace', ':insightId'), () => {
      insightRequest();
      return HttpResponse.json({});
    }),
    http.get(mockApiUrl(getCompareEvaluationsQueryKey, ':workspace'), () =>
      HttpResponse.json({
        workspace: WORKSPACE,
        baseline: 'first',
        candidate: 'second',
        metric: 'evaluators.judge',
        higher_is_better: true,
        n_pairs: 1,
        better: 0,
        same: 1,
        worse: 0,
        mean_paired_difference: 0,
        interval_low: 0,
        interval_high: 0,
        p_candidate_better: 0.5,
        interval_caveat: 'Only 1 paired test case: this 95% bootstrap interval is a weak estimate.',
      })
    )
  );

  const { unmount } = renderRoute(<ExperimentDetailRoute />, {
    history: `/workspaces/${WORKSPACE}/experiment/${GROUP_NAME}`,
    routes: [
      { path: ROUTES.workspace.experiment, element: <div>Experiment list destination</div> },
      {
        path: ROUTES.workspace.experimentDetail,
        element: <ExperimentDetailRoute />,
      },
    ],
  });

  return { insightRequest, unmount };
};

describe('ExperimentDetailRoute', () => {
  it('returns to the experiment list after successful deletion', async () => {
    mockGroup();
    server.use(
      http.delete(
        mockApiUrl(getGetExperimentQueryKey, ':workspace', ':name'),
        () => new HttpResponse(null, { status: 204 })
      )
    );
    await userEvent.click(
      await screen.findByRole('button', { name: `Delete experiment ${GROUP_NAME}` })
    );
    await userEvent.click(
      within(await screen.findByRole('dialog')).getByRole('button', { name: 'Delete Experiment' })
    );
    expect(await screen.findByText('Experiment list destination')).toBeVisible();
  });

  it('offers final deletion with an explicit evaluation cascade warning', async () => {
    mockGroup();
    await userEvent.click(
      await screen.findByRole('button', { name: `Delete experiment ${GROUP_NAME}` })
    );
    const dialog = await screen.findByRole('dialog');
    expect(
      within(dialog).getByText(
        /Evaluations belonging only to the selected experiments will also be deleted/
      )
    ).toBeVisible();
    expect(within(dialog).getByRole('button', { name: 'Delete Experiment' })).toBeVisible();
  });

  it('renders the group description and summary without requesting Optimizer when disabled', async () => {
    const { insightRequest } = mockGroup();

    expect(await screen.findByText('Editable group description')).toBeInTheDocument();
    expect(screen.getByText('Generated group summary')).toBeInTheDocument();
    expect(insightRequest).not.toHaveBeenCalled();
    expect(screen.queryByRole('link', { name: /originating insight/i })).not.toBeInTheDocument();
  });

  it('omits the summary panel for groups no producer has summarized', async () => {
    mockGroup({ summary: undefined });

    expect(await screen.findByText('Editable group description')).toBeInTheDocument();
    expect(screen.queryByText('Summary')).not.toBeInTheDocument();
  });

  it('keeps the rejected edit retryable when reconciliation also fails', async () => {
    const DRAFT = 'Description to retry';
    const ERROR_DETAIL = 'Experiment settings were rejected';
    const URL = mockApiUrl(getGetExperimentQueryKey, WORKSPACE, GROUP_NAME);
    const reconciliation = vi.fn();
    mockGroup();
    await screen.findByText(group.description);
    server.use(
      http.put(URL, () => HttpResponse.json({ detail: ERROR_DETAIL }, { status: 422 })),
      http.get(URL, () => {
        reconciliation();
        return HttpResponse.json({ detail: 'Reconciliation unavailable' }, { status: 503 });
      })
    );

    const user = userEvent.setup();
    await user.click(screen.getByRole('button', { name: 'Edit' }));
    const description = await screen.findByRole('textbox', { name: 'Description (Optional)' });
    await user.clear(description);
    await user.type(description, DRAFT);
    await user.click(screen.getByRole('button', { name: 'Save' }));

    expect(await screen.findByTestId('mock-toast-error')).toHaveTextContent(
      `Failed to update experiment: ${ERROR_DETAIL}`
    );
    expect(reconciliation).toHaveBeenCalled();
    const editor = within(await screen.findByRole('dialog', { name: 'Edit experiment' }));
    expect(editor.getByRole('textbox', { name: 'Description (Optional)' })).toHaveValue(DRAFT);
    expect(editor.getByRole('button', { name: 'Save' })).toBeEnabled();
  });

  it('toggles the scorecard', async () => {
    window.localStorage.clear();
    const user = userEvent.setup();
    mockGroup();

    await user.click(await screen.findByRole('button', { name: 'Scorecard' }));

    expect(await screen.findByText('Scorecard')).toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'Hide scorecard' })).toHaveAttribute(
      'aria-pressed',
      'true'
    );
  });

  it('offers editing and the view toggles in the command palette', async () => {
    window.localStorage.clear();
    mockGroup();
    await screen.findByRole('button', { name: 'Scorecard' });

    expect(
      pageActions()
        .filter((action) => action.enabled !== false)
        .map((action) => [action.id, action.title])
    ).toEqual([
      ['experiment.edit', 'Edit experiment'],
      ['experiment.toggle-trend', 'Show evaluations over time'],
      ['experiment.toggle-pareto', 'Show Pareto view'],
      ['experiment.toggle-scorecard', 'Show scorecard'],
    ]);

    act(() =>
      pageActions()
        .find((action) => action.id === 'experiment.toggle-scorecard')!
        .perform()
    );
    expect(await screen.findByRole('button', { name: 'Hide scorecard' })).toBeInTheDocument();

    act(() =>
      pageActions()
        .find((action) => action.id === 'experiment.edit')!
        .perform()
    );
    expect(await screen.findByRole('dialog')).toBeInTheDocument();
  });

  describe('over-time chart visibility', () => {
    const trendToggle = () => screen.getByRole('button', { name: /over time/i });

    beforeEach(() => {
      window.localStorage.clear();
    });

    it('shows the chart unasked when the experiment is flagged to evaluate over time', async () => {
      mockGroup({ show_evaluations_over_time: true });

      expect(await screen.findByText('Editable group description')).toBeInTheDocument();
      // aria-pressed is the toggle's own view of whether the chart is showing.
      expect(trendToggle()).toHaveAttribute('aria-pressed', 'true');
    });

    it('hides the chart on an unflagged experiment', async () => {
      mockGroup({ show_evaluations_over_time: false });

      expect(await screen.findByText('Editable group description')).toBeInTheDocument();
      expect(trendToggle()).toHaveAttribute('aria-pressed', 'false');
    });

    it("keeps the viewer's chart visible when an optimistic flag edit is rejected", async () => {
      const EDITED_DESCRIPTION = 'Optimistically edited description';
      const ERROR_DETAIL = 'Experiment settings were rejected';
      const { unmount } = mockGroup({ show_evaluations_over_time: false });
      let releasePut!: () => void;
      const putGate = new Promise<void>((resolve) => {
        releasePut = resolve;
      });
      const putStarted = vi.fn();
      server.use(
        http.put(mockApiUrl(getGetExperimentQueryKey, WORKSPACE, GROUP_NAME), async () => {
          putStarted();
          await putGate;
          return HttpResponse.json({ detail: ERROR_DETAIL }, { status: 422 });
        })
      );

      try {
        const description = await screen.findByText(group.description);
        const user = userEvent.setup();
        await user.click(trendToggle());
        expect(trendToggle()).toHaveAttribute('aria-pressed', 'true');

        await user.click(screen.getByRole('button', { name: 'Edit' }));
        const dialog = within(await screen.findByRole('dialog'));
        const input = dialog.getByRole('textbox', { name: 'Description (Optional)' });
        await user.clear(input);
        await user.type(input, EDITED_DESCRIPTION);
        await user.click(dialog.getByRole('switch', { name: 'Evaluate over time' }));
        await user.click(dialog.getByRole('button', { name: 'Save' }));

        await waitFor(() => expect(putStarted).toHaveBeenCalledOnce());
        await waitFor(() => expect(description).toHaveTextContent(EDITED_DESCRIPTION));
        releasePut();

        expect(
          await screen.findByText(`Failed to update experiment: ${ERROR_DETAIL}`)
        ).toBeVisible();
        expect(await screen.findByText(group.description)).toBeVisible();
        await user.click(dialog.getByRole('button', { name: 'Cancel' }));
        expect(trendToggle()).toHaveAttribute('aria-pressed', 'true');
      } finally {
        unmount();
        releasePut();
      }
    });

    it("lets a viewer's stored choice override the flag it was made against", async () => {
      window.localStorage.setItem(
        `nemo-studio:experiment-trend:${group.id}`,
        JSON.stringify({ visible: false, flag: true })
      );
      mockGroup({ show_evaluations_over_time: true });

      expect(await screen.findByText('Editable group description')).toBeInTheDocument();
      expect(trendToggle()).toHaveAttribute('aria-pressed', 'false');
    });

    it('deletes a stored choice the flag has moved under, so a round trip cannot revive it', async () => {
      const key = `nemo-studio:experiment-trend:${group.id}`;
      // Chosen while the flag was off; the owner has since turned it on.
      window.localStorage.setItem(key, JSON.stringify({ visible: true, flag: false }));
      mockGroup({ show_evaluations_over_time: true });

      expect(await screen.findByText('Editable group description')).toBeInTheDocument();
      // Merely ignoring it would leave it to apply again the next time the flag reads false.
      await waitFor(() => expect(window.localStorage.getItem(key)).toBeNull());
    });

    it('discards a value left in the older bare-boolean format', async () => {
      const key = `nemo-studio:experiment-trend:${group.id}`;
      window.localStorage.setItem(key, 'false');
      mockGroup({ show_evaluations_over_time: true });

      expect(await screen.findByText('Editable group description')).toBeInTheDocument();
      await waitFor(() => expect(window.localStorage.getItem(key)).toBeNull());
      expect(trendToggle()).toHaveAttribute('aria-pressed', 'true');
    });

    it('retires a stored choice once the flag has moved under it', async () => {
      // The viewer hid the chart while the flag was off; the owner has since turned it on.
      window.localStorage.setItem(
        `nemo-studio:experiment-trend:${group.id}`,
        JSON.stringify({ visible: false, flag: false })
      );
      mockGroup({ show_evaluations_over_time: true });

      expect(await screen.findByText('Editable group description')).toBeInTheDocument();
      expect(trendToggle()).toHaveAttribute('aria-pressed', 'true');
    });
  });

  it('links each evaluation name to its evaluation detail view', async () => {
    mockGroup({ evaluation_count: 1 }, [
      {
        id: 'first',
        name: 'first',
        workspace: WORKSPACE,
        experiment_ids: [group.id],
        dataset_name: 'dataset',
        created_at: '2026-10-11T02:00:00Z',
      },
    ]);

    const link = await screen.findByRole('link', { name: 'first' }, { timeout: 10_000 });
    expect(link).toHaveAttribute('href', `/workspaces/${WORKSPACE}/experiment/${GROUP_NAME}/first`);
  });

  it('opens the comparison charts in a modal when evaluations are compared', async () => {
    const evaluation = (name: string) => ({
      id: name,
      name,
      workspace: WORKSPACE,
      experiment_ids: [group.id],
      dataset_name: 'dataset',
      created_at: '2026-10-11T02:00:00Z',
      aggregate_scores: { judge: { mean: 1 } },
    });
    mockGroup({ evaluation_count: 2 }, [evaluation('first'), evaluation('second')]);
    const user = userEvent.setup();

    const firstRow = await screen.findByRole('row', { name: /first/ }, { timeout: 10_000 });
    await user.click(within(firstRow).getByRole('checkbox'));
    await user.click(within(screen.getByRole('row', { name: /second/ })).getByRole('checkbox'));
    await user.click(screen.getByRole('button', { name: 'Compare selected' }));

    const dialog = await screen.findByRole('dialog');
    expect(within(dialog).getByText('Comparing 2 evaluations')).toBeInTheDocument();
    expect(within(dialog).getByRole('combobox', { name: 'Baseline' })).toBeInTheDocument();
  });
});
