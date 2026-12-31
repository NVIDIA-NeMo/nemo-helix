// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

vi.hoisted(() => {
  vi.stubEnv('VITE_FF_AGENT_OPTIMIZATIONS_ENABLED', 'true');
});

import { ROUTES } from '@studio/constants/routes';
import { workspace1 } from '@studio/mocks/entity-store/projects';
import { agentRoutes } from '@studio/routes/groups/agentRoutes';
import {
  getAgentDetailRoute,
  getAgentEvaluationDetailRoute,
  getAgentOptimizationDetailRoute,
  getAgentTabRoute,
} from '@studio/routes/utils';
import { agentDetailRoutes } from '@studio/tests/util/agentDetailRoutes';
import { LOCATION_DISPLAY_TEST_ID } from '@studio/tests/util/constants';
import { LocationDisplay } from '@studio/tests/util/LocationDisplay';
import { renderRoute, screen, waitFor } from '@studio/tests/util/render';
import userEvent from '@testing-library/user-event';
import { matchRoutes, Outlet, useNavigate } from 'react-router';

const workspace = workspace1.workspace;
const agentName = 'react-agent';

const PageWithBack = () => {
  const navigate = useNavigate();
  return (
    <>
      <Outlet />
      <LocationDisplay />
      <button onClick={() => navigate(-1)}>Browser back</button>
    </>
  );
};

describe('agent tab routes', () => {
  const matchedPath = (path: string) => matchRoutes(agentRoutes, path)?.at(-1)?.route.path;

  it('keeps the tabs of an agent named `evaluations`', () => {
    expect(matchedPath(getAgentTabRoute(workspace, 'evaluations', 'logs'))).toBe(
      `${ROUTES.workspace.agentDetail}/logs`
    );
  });

  it.each([
    ['evaluation', getAgentEvaluationDetailRoute, ROUTES.workspace.agentEvaluationDetail],
    ['optimization', getAgentOptimizationDetailRoute, ROUTES.workspace.agentOptimizationDetail],
  ])('opens an %s job named after a tab', (_kind, getRoute, path) => {
    expect(matchedPath(getRoute(workspace, 'logs'))).toBe(path);
  });

  it.each([
    ['evaluations', getAgentEvaluationDetailRoute, ROUTES.workspace.agentEvaluationDetail],
    ['optimizations', getAgentOptimizationDetailRoute, ROUTES.workspace.agentOptimizationDetail],
  ])('redirects an old /agents/%s/:job link', async (section, getRoute, path) => {
    renderRoute(undefined, {
      history: `/workspaces/${workspace}/agents/${section}/job-1`,
      routes: [
        { path, element: <LocationDisplay /> },
        ...agentRoutes.filter((route) => route.path !== path),
      ],
    });

    expect((await screen.findByTestId(LOCATION_DISPLAY_TEST_ID)).textContent).toBe(
      getRoute(workspace, 'job-1')
    );
  });

  it('gives each tab its own history entry', async () => {
    const user = userEvent.setup();
    renderRoute(undefined, {
      history: getAgentDetailRoute(workspace, agentName),
      routes: [{ element: <PageWithBack />, children: agentDetailRoutes }],
    });

    await user.click(await screen.findByRole('tab', { name: 'Evaluations' }));
    await waitFor(() =>
      expect(screen.getByTestId(LOCATION_DISPLAY_TEST_ID).textContent).toBe(
        getAgentTabRoute(workspace, agentName, 'evaluations')
      )
    );

    await user.click(screen.getByRole('button', { name: 'Browser back' }));
    await waitFor(() =>
      expect(screen.getByRole('tab', { name: 'Overview' })).toHaveAttribute('aria-selected', 'true')
    );
  });
});
