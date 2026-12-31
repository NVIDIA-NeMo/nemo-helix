// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

vi.hoisted(() => {
  vi.stubEnv('VITE_FF_AGENT_CONTAINER_DEPLOYMENTS_ENABLED', 'true');
});

import { FABRIC_CONFIG_FORMAT } from '@nemo/common/src/utils/agents';
import { getAgentsListDeploymentsQueryKey } from '@nemo/sdk/generated/agents/agent-deployments';
import { getAgentsListAgentsQueryKey } from '@nemo/sdk/generated/agents/agents';
import { getBuildThenDeployRequest } from '@studio/api/agents/buildThenDeploy';
import { PLATFORM_BASE_URL } from '@studio/constants/environment';
import { ROUTES } from '@studio/constants/routes';
import { workspace1 } from '@studio/mocks/entity-store/projects';
import {} from '@studio/mocks/handlers/agentDeploymentCapabilities';
import { server } from '@studio/mocks/node';
import { CreateDeploymentModal } from '@studio/routes/agents/AgentsListRoute/CreateDeploymentModal';
import { getAgentsListRoute } from '@studio/routes/utils';
import {
  mockEnabledModes,
  mockExecutionProfiles,
} from '@studio/tests/util/mockAgentDeploymentCapabilities';
import { renderRoute, screen, waitFor } from '@studio/tests/util/render';
import { within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { http, HttpResponse } from 'msw';
import { useState } from 'react';
import { useLocation } from 'react-router';

const workspace = workspace1.workspace;
const agent = 'nemo-studio-assistant';
const deploymentsUrl = `${PLATFORM_BASE_URL}${getAgentsListDeploymentsQueryKey(':workspace')[0]}`;

interface CapturedDeployment {
  agent?: string;
  name?: string;
  deployment_mode?: string;
  image?: string;
  environment?: string;
}

const renderModal = () =>
  renderRoute(<CreateDeploymentModal open onClose={vi.fn()} workspace={workspace} agent={agent} />);

const captureCreate = (): { body?: CapturedDeployment } => {
  const captured: { body?: CapturedDeployment } = {};
  server.use(
    http.post(deploymentsUrl, async ({ request }) => {
      captured.body = (await request.json()) as CapturedDeployment;
      return HttpResponse.json({
        ...captured.body,
        name: captured.body.name ?? 'generated-deployment',
        workspace,
        status: 'pending',
      });
    })
  );
  return captured;
};

const GENERATED_NAME = expect.stringMatching(new RegExp(`^${agent}-[0-9a-f]{8}$`));

const PACKAGED_IMAGE = 'nemo-agents/default/my-agent:1.0';

const getDeploymentDialog = async (): Promise<HTMLDialogElement> => {
  const dialog = await screen.findByRole('dialog', { name: 'Deploy Agent' });
  if (!(dialog instanceof HTMLDialogElement)) {
    throw new Error('Deploy Agent did not render as a dialog');
  }
  return dialog;
};

describe('CreateDeploymentModal', () => {
  it('leaves the name to the server when the field is cleared', async () => {
    const user = userEvent.setup();
    const captured = captureCreate();
    renderModal();

    const dialog = await getDeploymentDialog();
    await user.clear(within(dialog).getByRole('textbox', { name: /Deployment Name/ }));
    expect(within(dialog).getByText('Leave empty to have one generated.')).toBeInTheDocument();
    await waitFor(() =>
      expect(within(dialog).getByRole('button', { name: 'Deploy' })).toBeEnabled()
    );
    await user.click(within(dialog).getByRole('button', { name: 'Deploy' }));

    await waitFor(() => expect(captured.body).toEqual({ agent, deployment_mode: 'subprocess' }));
  });

  it('prefills the name the server would generate', async () => {
    const user = userEvent.setup();
    const captured = captureCreate();
    renderModal();

    const dialog = await getDeploymentDialog();
    const name = within(dialog).getByRole('textbox', { name: /Deployment Name/ });
    expect((name as HTMLInputElement).value).toMatch(new RegExp(`^${agent}-[0-9a-f]{8}$`));
    expect(within(dialog).getByText(/Generated from the agent name/)).toBeInTheDocument();
    await waitFor(() =>
      expect(within(dialog).getByRole('button', { name: 'Deploy' })).toBeEnabled()
    );
    const generated = (name as HTMLInputElement).value;
    await user.click(within(dialog).getByRole('button', { name: 'Deploy' }));

    await waitFor(() =>
      expect(captured.body).toEqual({
        agent,
        name: generated,
        deployment_mode: 'subprocess',
      })
    );
  });

  describe('when the agent is picked in the modal', () => {
    const longAgent = `a${'b'.repeat(62)}`;

    const renderPicker = () => {
      server.use(
        http.get(`${PLATFORM_BASE_URL}${getAgentsListAgentsQueryKey(':workspace')[0]}`, () =>
          HttpResponse.json({
            data: ['foo-bar', 'foo', longAgent].map((name) => ({ name, workspace })),
          })
        )
      );
      renderRoute(<CreateDeploymentModal open onClose={vi.fn()} workspace={workspace} />);
    };

    const pickAgent = async (dialog: HTMLElement, name: string) => {
      const user = userEvent.setup();
      await user.click(await within(dialog).findByRole('combobox', { name: 'Agent' }));
      await user.click(await screen.findByRole('option', { name }));
    };

    const nameInput = (dialog: HTMLElement) =>
      within(dialog).getByRole<HTMLInputElement>('textbox', { name: /Deployment Name/ });

    it('regenerates the name when a different agent is picked', async () => {
      renderPicker();
      const dialog = await getDeploymentDialog();
      await pickAgent(dialog, 'foo-bar');
      await waitFor(() => expect(nameInput(dialog).value).toMatch(/^foo-bar-[0-9a-f]{8}$/));
      await pickAgent(dialog, 'foo');
      await waitFor(() => expect(nameInput(dialog).value).toMatch(/^foo-[0-9a-f]{8}$/));
    });

    it('keeps a cleared name empty', async () => {
      const user = userEvent.setup();
      renderPicker();
      const dialog = await getDeploymentDialog();
      await pickAgent(dialog, 'foo');
      await waitFor(() => expect(nameInput(dialog).value).toMatch(/^foo-[0-9a-f]{8}$/));
      await user.type(nameInput(dialog), 'x');
      await user.clear(nameInput(dialog));
      expect(within(dialog).getByText('Leave empty to have one generated.')).toBeInTheDocument();
      expect(nameInput(dialog).value).toBe('');
    });

    it('keeps the random suffix within the name length limit', async () => {
      renderPicker();
      const dialog = await getDeploymentDialog();
      await pickAgent(dialog, longAgent);
      await waitFor(() =>
        expect(nameInput(dialog).value).toMatch(
          new RegExp(`^${longAgent.slice(0, 54)}-[0-9a-f]{8}$`)
        )
      );
    });
  });

  describe('with agent environments', () => {
    const environmentsUrl = `${PLATFORM_BASE_URL}/apis/agents/v2/workspaces/:workspace/environments`;
    const agentUrl = `${PLATFORM_BASE_URL}/apis/agents/v2/workspaces/:workspace/agents/:name`;
    const specUrl = `${PLATFORM_BASE_URL}/apis/agents/v2/workspaces/:workspace/environment-specs/:name`;

    beforeEach(() => {
      server.use(
        http.get(environmentsUrl, () =>
          HttpResponse.json({
            data: [{ name: 'teams-top', workspace, environment_spec: 'teams-top-spec' }],
          })
        ),
        http.get(agentUrl, ({ params }) =>
          HttpResponse.json({
            name: params['name'],
            workspace,
            config: {
              mcp: { servers: { github: { env: { GITHUB_TOKEN: '${TEAMS_TOP_GITHUB_TOKEN}' } } } },
            },
          })
        ),
        http.get(`${environmentsUrl}/:name`, ({ params }) =>
          HttpResponse.json({ name: params['name'], workspace, environment_spec: 'teams-top-spec' })
        ),
        http.get(specUrl, () =>
          HttpResponse.json({ workspace, secrets: { TEAMS_TOP_GITHUB_TOKEN: 'default/gh' } })
        )
      );
    });

    const pickEnvironment = async (dialog: HTMLElement, name: string) => {
      const user = userEvent.setup();
      await user.click(within(dialog).getByRole('combobox', { name: 'Environment' }));
      await user.click(await screen.findByRole('option', { name }));
    };

    it('deploys under the selected environment', async () => {
      const user = userEvent.setup();
      const captured = captureCreate();
      renderModal();
      const dialog = await getDeploymentDialog();
      await pickEnvironment(dialog, 'teams-top');
      await user.click(within(dialog).getByRole('button', { name: 'Deploy' }));
      await waitFor(() =>
        expect(captured.body).toEqual({
          agent,
          name: GENERATED_NAME,
          deployment_mode: 'subprocess',
          environment: `${workspace}/teams-top`,
        })
      );
    });

    it('warns about MCP env vars in a container until an environment binds them', async () => {
      const user = userEvent.setup();
      renderModal();
      const dialog = await getDeploymentDialog();
      await user.click(await within(dialog).findByRole('combobox', { name: 'Runtime' }));
      await user.click(await screen.findByRole('option', { name: 'Docker' }));
      expect(
        await within(dialog).findByText(/\$\{TEAMS_TOP_GITHUB_TOKEN\}.*no environment is selected/)
      ).toBeInTheDocument();
      await pickEnvironment(dialog, 'teams-top');
      await waitFor(() =>
        expect(within(dialog).queryByText(/TEAMS_TOP_GITHUB_TOKEN/)).not.toBeInTheDocument()
      );
    });

    it('does not warn for a subprocess, which inherits the platform environment', async () => {
      renderModal();
      const dialog = await getDeploymentDialog();
      await within(dialog).findByRole('combobox', { name: 'Environment' });
      await waitFor(() =>
        expect(within(dialog).getByRole('button', { name: 'Deploy' })).toBeEnabled()
      );
      expect(within(dialog).queryByText(/TEAMS_TOP_GITHUB_TOKEN/)).not.toBeInTheDocument();
    });
  });

  it.each([
    ['deployment with spaces', 'deployment-with-spaces'],
    ['Invalid-deployment', 'invalid-deployment'],
  ])('shows preview and submits the sanitized name for %s', async (name, sanitized) => {
    const user = userEvent.setup();
    const captured = captureCreate();
    renderModal();

    const dialog = await getDeploymentDialog();
    await user.clear(within(dialog).getByRole('textbox', { name: /Deployment Name/ }));
    await user.type(within(dialog).getByRole('textbox', { name: /Deployment Name/ }), name);

    expect(await within(dialog).findByText(sanitized)).toBeInTheDocument();

    await user.click(within(dialog).getByRole('button', { name: 'Deploy' }));

    await waitFor(() =>
      expect(captured.body).toEqual({ agent, name: sanitized, deployment_mode: 'subprocess' })
    );
  });

  it('creates a Docker deployment with the selected container image', async () => {
    const user = userEvent.setup();
    const captured = captureCreate();
    renderModal();

    const dialog = await getDeploymentDialog();
    await user.click(await within(dialog).findByRole('combobox', { name: 'Runtime' }));
    await user.click(await screen.findByRole('option', { name: 'Docker' }));
    await user.click(await within(dialog).findByRole('radio', { name: /Use a specific image/ }));
    await user.type(
      within(dialog).getByRole('textbox', { name: 'Container Image' }),
      'nvcr.io/example/nemo-studio-assistant:poc'
    );
    await user.click(within(dialog).getByRole('button', { name: 'Deploy' }));

    await waitFor(() =>
      expect(captured.body).toEqual({
        agent,
        name: GENERATED_NAME,
        deployment_mode: 'docker',
        image: 'nvcr.io/example/nemo-studio-assistant:poc',
      })
    );
  });

  it('keeps a typed image when an earlier build loads afterwards', async () => {
    const jobsUrl = `${PLATFORM_BASE_URL}/apis/agents/v2/workspaces/:workspace/jobs/package`;
    let releaseJobs = () => {};
    const jobsHeld = new Promise<void>((resolve) => {
      releaseJobs = resolve;
    });
    server.use(
      http.get(jobsUrl, async () => {
        await jobsHeld;
        return HttpResponse.json({
          data: [{ name: 'pkg-old', created_at: '2026-01-02T03:04:05Z', spec: { agent } }],
          total: 1,
        });
      }),
      http.get(`${jobsUrl}/:name/status`, () => HttpResponse.json({ status: 'completed' })),
      http.get(`${jobsUrl}/:name/results/package_result/download`, () =>
        HttpResponse.json({ image: PACKAGED_IMAGE, agent, published: '' })
      )
    );
    const user = userEvent.setup();
    const captured = captureCreate();
    renderModal();

    const dialog = await getDeploymentDialog();
    await user.click(await within(dialog).findByRole('combobox', { name: 'Runtime' }));
    await user.click(await screen.findByRole('option', { name: 'Docker' }));
    await user.type(
      await within(dialog).findByRole('textbox', { name: 'Container Image' }),
      'nvcr.io/example/typed:1'
    );
    releaseJobs();
    await within(dialog).findByRole('radio', { name: /last built image/i });
    await user.click(within(dialog).getByRole('button', { name: 'Deploy' }));

    await waitFor(() =>
      expect(captured.body).toEqual({
        agent,
        name: GENERATED_NAME,
        deployment_mode: 'docker',
        image: 'nvcr.io/example/typed:1',
      })
    );
  });

  it('shows the runtime up front, defaulting to subprocess', async () => {
    renderModal();

    const dialog = await getDeploymentDialog();
    const runtime = await within(dialog).findByRole('combobox', { name: 'Runtime' });

    expect(runtime).toBeVisible();
    expect(runtime).toHaveTextContent('Subprocess');
  });

  it("surfaces the server's refusal when no image resolves", async () => {
    server.use(
      http.post(deploymentsUrl, () =>
        HttpResponse.json(
          {
            detail:
              "deployment_mode 'docker' requires a container image. Set 'image' on the request, or configure 'deployments.default_image'.",
          },
          { status: 400 }
        )
      )
    );
    const user = userEvent.setup();
    renderModal();

    const dialog = await getDeploymentDialog();
    await user.click(await within(dialog).findByRole('combobox', { name: 'Runtime' }));
    await user.click(await screen.findByRole('option', { name: 'Docker' }));
    await user.click(within(dialog).getByRole('button', { name: 'Deploy' }));

    expect(await within(dialog).findByText(/requires a container image/)).toBeInTheDocument();
  });

  it('submits without an image so a configured default can apply', async () => {
    const captured = captureCreate();
    const user = userEvent.setup();
    renderModal();

    const dialog = await getDeploymentDialog();
    await user.click(await within(dialog).findByRole('combobox', { name: 'Runtime' }));
    await user.click(await screen.findByRole('option', { name: 'Docker' }));
    await user.click(within(dialog).getByRole('button', { name: 'Deploy' }));

    await waitFor(() => expect(captured.body?.deployment_mode).toBe('docker'));
    expect(captured.body?.image).toBeUndefined();
  });

  describe('on a platform that only deploys to Kubernetes', () => {
    beforeEach(() => mockEnabledModes('subprocess', 'k8s'));

    it('deploys a packaged image to Kubernetes', async () => {
      const user = userEvent.setup();
      const captured = captureCreate();
      renderModal();

      const dialog = await getDeploymentDialog();
      await user.click(await within(dialog).findByRole('combobox', { name: 'Runtime' }));
      await user.click(await screen.findByRole('option', { name: 'Kubernetes' }));
      await user.click(await within(dialog).findByRole('radio', { name: /Use a specific image/ }));
      await user.type(
        within(dialog).getByRole('textbox', { name: 'Container Image' }),
        PACKAGED_IMAGE
      );
      await user.click(within(dialog).getByRole('button', { name: 'Deploy' }));

      await waitFor(() =>
        expect(captured.body).toEqual({
          agent,
          name: GENERATED_NAME,
          deployment_mode: 'k8s',
          image: PACKAGED_IMAGE,
        })
      );
    });

    it('offers only the runtimes the platform can run', async () => {
      const user = userEvent.setup();
      renderModal();

      const dialog = await getDeploymentDialog();
      const runtime = await within(dialog).findByRole('combobox', { name: 'Runtime' });
      await user.click(runtime);

      const options = await within(
        await screen.findByRole('listbox', { name: 'Runtime' })
      ).findAllByRole('option');
      expect(options.map((option) => option.textContent)).toEqual(['Subprocess', 'Kubernetes']);
    });
  });

  it('drops the container options when the platform only runs subprocesses', async () => {
    mockEnabledModes('subprocess');
    renderModal();

    const dialog = await getDeploymentDialog();
    await waitFor(() =>
      expect(within(dialog).getByRole('button', { name: 'Deploy' })).toBeEnabled()
    );
    expect(within(dialog).queryByRole('combobox', { name: 'Runtime' })).not.toBeInTheDocument();
  });

  describe('when the platform turns subprocess off', () => {
    beforeEach(() => mockEnabledModes('k8s'));

    it('defaults to a container runtime and shows it', async () => {
      const user = userEvent.setup();
      const captured = captureCreate();
      renderModal();

      const dialog = await getDeploymentDialog();
      const runtime = await within(dialog).findByRole('combobox', { name: 'Runtime' });
      await waitFor(() => expect(runtime).toHaveTextContent('Kubernetes'));
      expect(runtime).toBeVisible();
      await user.click(within(dialog).getByRole('button', { name: 'Deploy' }));

      await waitFor(() =>
        expect(captured.body).toEqual({ agent, name: GENERATED_NAME, deployment_mode: 'k8s' })
      );
    });

    it('does not offer subprocess', async () => {
      const user = userEvent.setup();
      renderModal();

      const dialog = await getDeploymentDialog();
      const runtime = await within(dialog).findByRole('combobox', { name: 'Runtime' });
      await waitFor(() => expect(runtime).toHaveTextContent('Kubernetes'));
      await user.click(runtime);

      const options = await within(
        await screen.findByRole('listbox', { name: 'Runtime' })
      ).findAllByRole('option');
      expect(options.map((option) => option.textContent)).toEqual(['Kubernetes']);
    });

    it('keeps the runtime shown when the modal reopens', async () => {
      const user = userEvent.setup();
      const Harness = () => {
        const [open, setOpen] = useState(true);
        return (
          <>
            <button onClick={() => setOpen(true)}>Reopen</button>
            <CreateDeploymentModal
              open={open}
              onClose={() => setOpen(false)}
              workspace={workspace}
              agent={agent}
            />
          </>
        );
      };
      renderRoute(<Harness />);
      const dialog = await getDeploymentDialog();
      await waitFor(() =>
        expect(within(dialog).getByRole('combobox', { name: 'Runtime' })).toBeVisible()
      );

      await user.click(within(dialog).getByRole('button', { name: 'Cancel' }));
      await waitFor(() => expect(screen.queryByRole('dialog')).not.toBeInTheDocument());
      await user.click(screen.getByRole('button', { name: 'Reopen' }));

      const reopened = await getDeploymentDialog();
      await waitFor(() =>
        expect(within(reopened).getByRole('combobox', { name: 'Runtime' })).toBeVisible()
      );
    });
  });

  it('explains and blocks deploying when no runtime is enabled', async () => {
    mockEnabledModes();
    renderModal();

    const dialog = await getDeploymentDialog();
    expect(
      await within(dialog).findByText(/no deployment mode enabled for agents/)
    ).toBeInTheDocument();
    expect(within(dialog).getByRole('button', { name: 'Deploy' })).toBeDisabled();
  });

  describe('for an agent the platform can build an image for', () => {
    const agentUrl = `${PLATFORM_BASE_URL}/apis/agents/v2/workspaces/:workspace/agents/:name`;

    const AgentDetailStub = () => {
      const request = getBuildThenDeployRequest(useLocation().state);
      return (
        <div>
          {request
            ? `Build then deploy ${request.mode} as ${request.deploymentName} to ${request.registry}`
            : ''}
        </div>
      );
    };

    const renderOnRoutes = () =>
      renderRoute(undefined, {
        history: getAgentsListRoute(workspace),
        routes: [
          {
            path: ROUTES.workspace.agentsList,
            element: (
              <CreateDeploymentModal open onClose={vi.fn()} workspace={workspace} agent={agent} />
            ),
          },
          { path: `${ROUTES.workspace.agentDetail}/*`, element: <AgentDetailStub /> },
        ],
      });

    const chooseDocker = async (dialog: HTMLElement, user: ReturnType<typeof userEvent.setup>) => {
      await user.click(await within(dialog).findByRole('combobox', { name: 'Runtime' }));
      await user.click(await screen.findByRole('option', { name: 'Docker' }));
    };

    beforeEach(() => {
      server.use(
        http.get(agentUrl, ({ params }) =>
          HttpResponse.json({
            name: params['name'],
            workspace,
            config_format: FABRIC_CONFIG_FORMAT,
          })
        )
      );
    });

    it('builds an image first when the runtime has no default image', async () => {
      const user = userEvent.setup();
      const captured = captureCreate();
      renderOnRoutes();

      const dialog = await getDeploymentDialog();
      await user.clear(within(dialog).getByRole('textbox', { name: /Deployment Name/ }));
      await user.type(within(dialog).getByRole('textbox', { name: /Deployment Name/ }), 'prod');
      await chooseDocker(dialog, user);
      const buildAndDeploy = await within(dialog).findByRole('button', {
        name: 'Build image and deploy',
      });
      expect(within(dialog).getByRole('radio', { name: /Build from this agent/ })).toBeChecked();
      expect(
        within(dialog).queryByRole('textbox', { name: /Push to registry/ })
      ).not.toBeInTheDocument();
      await user.click(buildAndDeploy);

      expect(
        await screen.findByText('Build then deploy docker as prod to undefined')
      ).toBeInTheDocument();
      expect(captured.body).toBeUndefined();
    });

    it('holds the submit until the agent loads, so the build is not skipped', async () => {
      let releaseAgent = () => {};
      const agentReleased = new Promise<void>((resolve) => {
        releaseAgent = resolve;
      });
      server.use(
        http.get(agentUrl, async ({ params }) => {
          await agentReleased;
          return HttpResponse.json({
            name: params['name'],
            workspace,
            config_format: FABRIC_CONFIG_FORMAT,
          });
        })
      );
      const user = userEvent.setup();
      const captured = captureCreate();
      renderOnRoutes();

      const dialog = await getDeploymentDialog();
      await chooseDocker(dialog, user);
      expect(within(dialog).getByRole('button', { name: 'Deploy' })).toBeDisabled();

      releaseAgent();
      expect(
        await within(dialog).findByRole('button', { name: 'Build image and deploy' })
      ).toBeEnabled();
      expect(captured.body).toBeUndefined();
    });

    it('deploys a typed image directly', async () => {
      const user = userEvent.setup();
      const captured = captureCreate();
      renderOnRoutes();

      const dialog = await getDeploymentDialog();
      await chooseDocker(dialog, user);
      await within(dialog).findByRole('button', { name: 'Build image and deploy' });
      await user.click(within(dialog).getByRole('radio', { name: /Use a specific image/ }));
      await user.type(
        within(dialog).getByRole('textbox', { name: 'Container Image' }),
        PACKAGED_IMAGE
      );
      await user.click(within(dialog).getByRole('button', { name: 'Deploy' }));

      await waitFor(() =>
        expect(captured.body).toEqual({
          agent,
          name: GENERATED_NAME,
          deployment_mode: 'docker',
          image: PACKAGED_IMAGE,
        })
      );
    });

    it('pushes the build to a registry when deploying to Kubernetes', async () => {
      mockEnabledModes('subprocess', 'k8s');
      const user = userEvent.setup();
      renderOnRoutes();

      const dialog = await getDeploymentDialog();
      await user.clear(within(dialog).getByRole('textbox', { name: /Deployment Name/ }));
      await user.type(within(dialog).getByRole('textbox', { name: /Deployment Name/ }), 'prod');
      await user.click(await within(dialog).findByRole('combobox', { name: 'Runtime' }));
      await user.click(await screen.findByRole('option', { name: 'Kubernetes' }));
      await user.type(
        await within(dialog).findByRole('textbox', { name: /Push to registry/ }),
        'nvcr.io/my-org'
      );
      await user.click(within(dialog).getByRole('button', { name: 'Build image and deploy' }));

      expect(
        await screen.findByText('Build then deploy k8s as prod to nvcr.io/my-org')
      ).toBeInTheDocument();
    });

    it('shows the CLI steps and deploys without building when the platform cannot build images', async () => {
      mockExecutionProfiles([{ profile: 'default', backend: 'docker' }]);
      const user = userEvent.setup();
      const captured = captureCreate();
      renderOnRoutes();

      const dialog = await getDeploymentDialog();
      await chooseDocker(dialog, user);
      expect(await within(dialog).findByText(/can.t build images/)).toBeInTheDocument();
      expect(
        within(dialog).queryByRole('radio', { name: /Build from this agent/ })
      ).not.toBeInTheDocument();
      await user.click(within(dialog).getByRole('button', { name: 'Deploy' }));

      await waitFor(() => expect(captured.body?.deployment_mode).toBe('docker'));
    });
  });
});
