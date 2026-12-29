// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

vi.hoisted(() => {
  vi.stubEnv('VITE_FF_INTAKE_ENABLED', 'true');
  vi.stubEnv('VITE_FF_AGENT_CONTAINER_DEPLOYMENTS_ENABLED', 'true');
});

import { PLATFORM_BASE_URL } from '@studio/constants/environment';
import { ROUTES } from '@studio/constants/routes';
import { workspace1 } from '@studio/mocks/entity-store/projects';
import { server } from '@studio/mocks/node';
import { AgentDetailRoute } from '@studio/routes/agents/AgentDetailRoute';
import {
  getAgentDetailRoute,
  getAgentEvaluationsTabRoute,
  getAgentRunEvaluationRoute,
} from '@studio/routes/utils';
import { LOCATION_DISPLAY_TEST_ID } from '@studio/tests/util/constants';
import { LocationDisplay } from '@studio/tests/util/LocationDisplay';
import { renderRoute, screen, within } from '@studio/tests/util/render';
import { waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { delay, http, HttpResponse } from 'msw';

const agentName = 'react-agent';
const workspace = workspace1.workspace;

const renderDetail = () =>
  renderRoute(undefined, {
    history: getAgentDetailRoute(workspace, agentName),
    routes: [{ path: ROUTES.workspace.agentDetail, element: <AgentDetailRoute /> }],
  });

/** The agent page, plus a stand-in for the Run Agent Evaluation page that reports where it is. */
const renderWithWizardRoute = () =>
  renderRoute(undefined, {
    history: getAgentDetailRoute(workspace, agentName),
    routes: [
      { path: ROUTES.workspace.agentDetail, element: <AgentDetailRoute /> },
      { path: ROUTES.workspace.agentEvaluationNew, element: <LocationDisplay /> },
    ],
  });

const currentLocation = () => screen.getByTestId(LOCATION_DISPLAY_TEST_ID).textContent;

const BUILT_IMAGE = 'nemo-agents/default/react-agent:1.0';
const agentsUrl = '*/apis/agents/v2/workspaces/:workspace/agents';
const deploymentsUrl = '*/apis/agents/v2/workspaces/:workspace/deployments';
const jobsUrl = '*/apis/agents/v2/workspaces/:workspace/jobs/package';

/** A Fabric agent whose most recent packaging job already produced BUILT_IMAGE. */
const mockPreviouslyPackagedAgent = () => {
  server.use(
    http.get(`${agentsUrl}/:name`, () =>
      HttpResponse.json({
        name: agentName,
        workspace,
        description: '',
        created_at: '2026-04-20T10:00:00Z',
        config: { models: { default: { model: 'nvidia/test-model' } } },
        config_format: 'nemo-agents-spec-v1',
      })
    ),
    http.get(jobsUrl, () =>
      HttpResponse.json({ data: [{ name: 'pkg-1', spec: { agent: agentName } }], total: 1 })
    ),
    http.get(`${jobsUrl}/:name/status`, () => HttpResponse.json({ status: 'completed' })),
    http.get(`${jobsUrl}/:name/logs`, () => HttpResponse.json({ data: [], next_page: null })),
    http.get(`${jobsUrl}/:name/results/package_result/download`, () =>
      HttpResponse.json({ image: BUILT_IMAGE, agent: agentName, published: '' })
    )
  );
};

describe('AgentDetailRoute', () => {
  beforeEach(() => {
    server.use(
      http.get(`${deploymentsUrl}/:name/logs`, () =>
        HttpResponse.json({ data: [], next_offset: 0 })
      ),
      http.get(`${deploymentsUrl}/:name/logs/stream`, () => delay('infinite'))
    );
  });

  it('renders the agent as a full page with tabs and header actions', async () => {
    renderDetail();

    expect(await screen.findByTestId('nv-page-header-heading')).toHaveTextContent(agentName);
    expect(screen.getByRole('tab', { name: 'Overview' })).toHaveAttribute('aria-selected', 'true');
    expect(screen.getByRole('tab', { name: 'Deployment' })).toBeInTheDocument();
    expect(screen.getByRole('tab', { name: 'Evaluations' })).toBeInTheDocument();
    expect(screen.queryByRole('tab', { name: 'Logs' })).not.toBeInTheDocument();
    expect(screen.getByRole('tab', { name: 'Chat' })).toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'Agent config' })).toBeInTheDocument();
    expect(screen.queryByRole('tab', { name: 'Configuration' })).not.toBeInTheDocument();
    await waitFor(() => {
      expect(screen.getAllByRole('button', { name: 'Run Evaluation' })).toHaveLength(1);
    });
    // The overview's experiments panel now offers the registry's create action, which
    // opens the same Run Evaluation modal — submitting an evaluation is how an
    // experiment comes into being.
    // The panel shows a skeleton until the evaluations query settles, so wait for it.
    expect(await screen.findByRole('button', { name: 'Create Experiment' })).toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'Deploy' })).toBeInTheDocument();
    expect(screen.queryByRole('dialog')).not.toBeInTheDocument();
  });

  it('lands on the overview tab with trace statistics and the details panel', async () => {
    renderDetail();

    expect(await screen.findByText('Trace statistics')).toBeInTheDocument();
    expect(screen.getByText('Agent ID')).toBeInTheDocument();
    expect(screen.getByText('Created')).toBeInTheDocument();
  });

  it('narrows the header to a single primary action off the overview tab', async () => {
    const user = userEvent.setup();
    renderDetail();

    await user.click(await screen.findByRole('tab', { name: 'Deployment' }));

    expect(await screen.findByRole('button', { name: 'Deploy' })).toBeInTheDocument();
    expect(screen.queryByRole('button', { name: 'Run Evaluation' })).not.toBeInTheDocument();
    expect(screen.queryByRole('button', { name: 'Open traces' })).not.toBeInTheDocument();
  });

  it('offers Upload instead of Deploy for an agent registered from traces (empty config)', async () => {
    const user = userEvent.setup();
    server.use(
      http.get(`${agentsUrl}/:name`, () =>
        HttpResponse.json({
          name: agentName,
          workspace,
          description: '',
          created_at: '2026-04-20T10:00:00Z',
          config: {},
        })
      )
    );
    server.use(http.get(deploymentsUrl, () => HttpResponse.json({ data: [], total: 0 })));
    renderDetail();

    await user.click(await screen.findByRole('tab', { name: 'Deployment' }));

    expect(
      await screen.findByText(/Add the agent’s code or config to deploy it from Studio/)
    ).toBeInTheDocument();
    expect(screen.queryByRole('button', { name: 'Deploy' })).not.toBeInTheDocument();
    expect(screen.queryByRole('button', { name: 'Deploy this Agent' })).not.toBeInTheDocument();

    await user.click(screen.getAllByRole('button', { name: 'Upload' })[0]!);

    expect(await screen.findByDisplayValue(`${agentName}-v2`)).toBeInTheDocument();
  });

  it('does not offer Upload while the agent is still loading', async () => {
    server.use(http.get(`${agentsUrl}/:name`, () => delay('infinite')));
    renderDetail();

    const deploy = await screen.findByRole('button', { name: 'Deploy' });

    expect(deploy).toBeDisabled();
    expect(screen.queryByRole('button', { name: 'Upload' })).not.toBeInTheDocument();
  });

  it('keeps Optimize disabled on the optimizations tab while the agent is still loading', async () => {
    const user = userEvent.setup();
    server.use(http.get(`${agentsUrl}/:name`, () => delay('infinite')));
    renderDetail();

    await user.click(await screen.findByRole('tab', { name: /Optimizations/ }));

    expect(await screen.findByRole('button', { name: 'Optimize' })).toBeDisabled();
  });

  it('shows the logs of the deployment picked in the header', async () => {
    const user = userEvent.setup();
    const logRequests: string[] = [];
    server.use(
      http.get(`${deploymentsUrl}/:name/logs`, ({ params }) => {
        logRequests.push(String(params['name']));
        return HttpResponse.json({ data: [], next_offset: 0 });
      }),
      http.get(deploymentsUrl, () =>
        HttpResponse.json({
          data: ['dep-a', 'dep-b'].map((name) => ({
            name,
            workspace,
            agent: agentName,
            status: 'running',
          })),
          total: 2,
        })
      )
    );
    renderDetail();
    await user.click(await screen.findByRole('tab', { name: 'Deployment' }));

    const panel = within(await screen.findByRole('tabpanel', { name: 'Deployment' }));
    expect(await panel.findByText('dep-a')).toBeInTheDocument();

    await user.click(screen.getByRole('button', { name: 'Deployment' }));
    await user.click(await screen.findByRole('menuitem', { name: /dep-b/ }));
    expect(await panel.findByText('dep-b')).toBeInTheDocument();
    expect(panel.queryByText('dep-a')).not.toBeInTheDocument();
    await waitFor(() => expect(logRequests).toEqual(['dep-a', 'dep-b']));
  });

  it('switches to the chat tab', async () => {
    const user = userEvent.setup();
    renderDetail();

    await user.click(await screen.findByRole('tab', { name: 'Chat' }));

    expect(screen.getByRole('tab', { name: 'Chat' })).toHaveAttribute('aria-selected', 'true');
    expect(await screen.findByRole('textbox', { name: /Task prompt/i })).toBeInTheDocument();
  });

  it('refreshes deployments when the chat tab opens', async () => {
    let requests = 0;
    server.use(
      http.get(`${PLATFORM_BASE_URL}/apis/agents/v2/workspaces/:workspace/deployments`, () => {
        requests++;
      })
    );
    const user = userEvent.setup();
    renderDetail();
    await waitFor(() => expect(requests).toBe(1));

    await user.click(await screen.findByRole('tab', { name: 'Chat' }));

    await waitFor(() => expect(requests).toBe(2));
  });

  it("offers this agent's last built image when deploying a container, without defaulting to it", async () => {
    mockPreviouslyPackagedAgent();
    let body: unknown;
    server.use(
      http.post(deploymentsUrl, async ({ request }) => {
        body = await request.json();
        return HttpResponse.json({ name: 'dep-1', workspace, status: 'pending' });
      })
    );
    renderDetail();
    const user = userEvent.setup();

    await user.click(await screen.findByRole('tab', { name: 'Deployment' }));
    await user.click(screen.getAllByRole('button', { name: /^Deploy$/ })[0]);
    const dialog = await screen.findByRole('dialog', { name: 'Deploy Agent' });
    await user.click(await within(dialog).findByRole('combobox', { name: 'Runtime' }));
    await user.click(await screen.findByRole('option', { name: 'Docker' }));

    const latest = await within(dialog).findByRole('radio', { name: /Use last built image/ });
    expect(latest).not.toBeChecked();
    expect(within(dialog).getByRole('radio', { name: /Build from this agent/ })).toBeChecked();
    expect(within(dialog).getByText(new RegExp(BUILT_IMAGE))).toBeInTheDocument();

    await user.click(latest);
    await user.click(within(dialog).getByRole('button', { name: 'Deploy' }));

    await waitFor(() =>
      expect(body).toEqual({
        agent: agentName,
        name: expect.stringMatching(new RegExp(`^${agentName}-[0-9a-f]{8}$`)),
        deployment_mode: 'docker',
        image: BUILT_IMAGE,
      })
    );
  });

  it('opens the agent config as masked JSON from the settings button', async () => {
    const user = userEvent.setup();
    renderDetail();

    await screen.findByText('nat-workflow-v1');
    await user.click(screen.getByRole('button', { name: 'Agent config' }));

    const dialog = await screen.findByRole('dialog');
    await waitFor(() => expect(dialog).toHaveTextContent('react_agent'));
    expect(dialog).toHaveTextContent('••••••••');
    expect(dialog).not.toHaveTextContent('not-used');
  });

  it("shows the agent's description in the overview Details panel, not the page header", async () => {
    const description = 'A long agent description that would otherwise bloat the header row.';
    server.use(
      http.get(
        `${PLATFORM_BASE_URL}/apis/agents/v2/workspaces/:workspace/agents/:name`,
        ({ params }) =>
          HttpResponse.json({
            name: params['name'],
            workspace: params['workspace'],
            description,
            config: {},
            config_format: 'nat-workflow-v1',
          })
      )
    );

    renderDetail();

    const descriptionEl = await screen.findByText(description);
    expect(descriptionEl).toBeInTheDocument();
    // The header carries the name and status only - no description, no model.
    expect(
      within(screen.getByTestId('nv-page-header-heading')).queryByText(description)
    ).not.toBeInTheDocument();
  });

  it('opens the Run Agent Evaluation page from the header', async () => {
    const user = userEvent.setup();
    renderWithWizardRoute();

    const [headerButton] = await screen.findAllByRole('button', { name: 'Run Evaluation' });
    await waitFor(() => expect(headerButton).toBeEnabled());
    await user.click(headerButton);

    await waitFor(() =>
      expect(currentLocation()).toBe(getAgentRunEvaluationRoute(workspace, agentName))
    );
  });

  it('sends an old ?action=run-evaluation link to the Run Agent Evaluation page', async () => {
    renderRoute(undefined, {
      history: `${getAgentEvaluationsTabRoute(workspace, agentName)}&action=run-evaluation`,
      routes: [
        { path: ROUTES.workspace.agentDetail, element: <AgentDetailRoute /> },
        { path: ROUTES.workspace.agentEvaluationNew, element: <LocationDisplay /> },
      ],
    });

    await waitFor(() =>
      expect(currentLocation()).toBe(getAgentRunEvaluationRoute(workspace, agentName))
    );
  });
});
