// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import type { AgentDeployment } from '@nemo/sdk/generated/agents/schema/AgentDeployment';
import type { AgentSpecSource } from '@studio/api/agents/useAgentSpecFileset';
import { server } from '@studio/mocks/node';
import type { PendingImageBuild } from '@studio/routes/agents/AgentDetailRoute/BuildThenDeploy';
import { DeploymentsTab } from '@studio/routes/agents/AgentDetailRoute/DeploymentsTab';
import { renderRoute, screen, within } from '@studio/tests/util/render';
import userEvent from '@testing-library/user-event';
import { http, HttpResponse } from 'msw';

vi.mock('@studio/routes/agents/AgentDetailRoute/DeploymentLogsView', () => ({
  DeploymentLogsView: ({ deploymentName }: { deploymentName: string }) => (
    <div data-testid="logs">{deploymentName}</div>
  ),
}));

const STAGED = 'a'.repeat(40);
const MOVED = 'b'.repeat(40);

const LONG_ERROR =
  "No container-reachable inference base URL for k8s deployment: platform base URL 'http://127.0.0.1:8080' is not usable from an agent pod and no internal API Service URL is set. Set NEMO_INTERNAL_BASE_URL / NHX_INTERNAL_BASE_URL (or deploy with a cluster-internal gateway address).";

const failedDeployment = {
  name: 'calculator-agent-2-17aa2130',
  workspace: 'default',
  status: 'failed',
  error: LONG_ERROR,
} as AgentDeployment;

const DELETING_MESSAGE = 'Waiting for backend to delete deployment';

const DEPLOYMENT_URL = '*/apis/agents/v2/workspaces/:workspace/deployments/:name';

const source = (revision: string): AgentSpecSource => ({
  repository: 'acme/agents',
  trackedRevision: 'main',
  revision,
  webUrl: `https://github.com/acme/agents/tree/${revision}`,
  commitUrl: (commit) => `https://github.com/acme/agents/commit/${commit}`,
});

const deployment = (overrides: Partial<AgentDeployment> = {}): AgentDeployment =>
  ({ name: 'calc-dep', status: 'running', ...overrides }) as AgentDeployment;

const renderTab = (
  selectedDeployment?: AgentDeployment,
  specSource?: AgentSpecSource,
  pendingBuild?: PendingImageBuild
) =>
  renderRoute(
    <DeploymentsTab
      agentName="calculator-agent"
      isDeploymentsLoading={false}
      isDeploying={false}
      onDeploy={vi.fn()}
      onChat={vi.fn()}
      onDelete={vi.fn()}
      selectedDeployment={selectedDeployment}
      canDeploy
      specSource={specSource}
      workspace="default"
      pendingBuild={pendingBuild}
    />
  );

describe('DeploymentsTab build error', () => {
  it('shows why the build could not start and can be dismissed', async () => {
    const onDismissBuildError = vi.fn();
    renderRoute(
      <DeploymentsTab
        isDeploymentsLoading={false}
        isDeploying={false}
        onDeploy={vi.fn()}
        onChat={vi.fn()}
        onDelete={vi.fn()}
        canDeploy
        workspace="default"
        buildError="Could not start the image build: no index serves it"
        onDismissBuildError={onDismissBuildError}
      />
    );

    expect(screen.getByText(/no index serves it/)).toBeInTheDocument();
    await userEvent.click(screen.getByRole('button', { name: 'Dismiss banner' }));
    expect(onDismissBuildError).toHaveBeenCalled();
  });
});

describe('DeploymentsTab pending image build', () => {
  it('shows the build in place of the empty state', () => {
    renderTab(undefined, undefined, { mode: 'docker', jobName: 'pkg-1', isStalled: false });

    const row = screen.getByTestId('pending-image-build');
    expect(row).toHaveTextContent('Building an image to deploy');
    expect(row).toHaveTextContent('Docker');
    expect(row).toHaveTextContent(/Deploys when the build finishes/);
    expect(within(row).getByLabelText('Building image')).toBeInTheDocument();
    expect(screen.queryByText(/No deployments yet/)).not.toBeInTheDocument();
  });

  it('sits above the selected deployment', () => {
    renderTab(deployment(), undefined, { mode: 'k8s', isStalled: false });

    expect(screen.getByTestId('pending-image-build')).toHaveTextContent('Kubernetes');
    expect(screen.getByTestId('logs')).toBeInTheDocument();
  });

  it('stops spinning and warns when the build has not started', () => {
    renderTab(undefined, undefined, { mode: 'docker', jobName: 'pkg-1', isStalled: true });

    const row = screen.getByTestId('pending-image-build');
    expect(row).toHaveTextContent('Waiting for the image build to start');
    expect(row).toHaveTextContent(/has not started/);
    expect(within(row).getByLabelText('Image build not started')).toBeInTheDocument();
    expect(within(row).queryByLabelText('Building image')).not.toBeInTheDocument();
  });
});

describe('DeploymentsTab staged commit', () => {
  it('links the staged commit to GitHub, opened away from Studio', () => {
    renderTab(deployment({ spec_revision: STAGED }), source(STAGED));

    const link = screen.getByRole('link', { name: 'aaaaaaa' });
    expect(link).toHaveAttribute('href', `https://github.com/acme/agents/commit/${STAGED}`);
    expect(link).toHaveAttribute('target', '_blank');
    expect(link).toHaveAttribute('rel', expect.stringContaining('noopener'));
  });

  it('names the newer commit the source points at', () => {
    renderTab(deployment({ spec_revision: STAGED }), source(MOVED));

    expect(screen.getByText(/source is now/)).toBeInTheDocument();
    expect(screen.getByRole('link', { name: 'bbbbbbb' })).toHaveAttribute(
      'href',
      `https://github.com/acme/agents/commit/${MOVED}`
    );
  });

  it('says nothing about the source while the deployment is on its current commit', () => {
    renderTab(deployment({ spec_revision: STAGED }), source(STAGED));

    expect(screen.queryByText(/source is now/)).not.toBeInTheDocument();
  });

  it('names the commit without a link when the source is gone', () => {
    renderTab(deployment({ spec_revision: STAGED }));

    expect(screen.getByText('aaaaaaa')).toBeInTheDocument();
    expect(screen.queryByRole('link', { name: 'aaaaaaa' })).not.toBeInTheDocument();
  });

  it('says nothing for a deployment that staged no fileset', () => {
    renderTab(deployment(), source(STAGED));

    expect(screen.queryByText(/Commit/)).not.toBeInTheDocument();
  });
});

describe('DeploymentsTab', () => {
  it('invites a deploy when there are no deployments', () => {
    renderTab();

    expect(screen.getByText(/No deployments yet/)).toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'Deploy this Agent' })).toBeInTheDocument();
  });

  it('shows the failure above the logs', async () => {
    server.use(
      http.get(DEPLOYMENT_URL, () =>
        HttpResponse.json({ ...failedDeployment, error: 'Pull failed' })
      )
    );
    renderTab({ ...failedDeployment, error: '' });

    const message = await screen.findByText('Pull failed');
    expect(message.compareDocumentPosition(screen.getByTestId('logs'))).toBe(
      Node.DOCUMENT_POSITION_FOLLOWING
    );
  });

  it('shows why a delete is stuck, which the list endpoint withholds', async () => {
    server.use(
      http.get(DEPLOYMENT_URL, ({ params }) =>
        HttpResponse.json({ name: params.name, status: 'deleting', error: DELETING_MESSAGE })
      )
    );
    renderTab(deployment({ workspace: 'default', status: 'deleting' }));

    expect(await screen.findByText(DELETING_MESSAGE)).toBeInTheDocument();
    expect(screen.queryByText('Show more')).not.toBeInTheDocument();
  });

  it('makes a long failure message readable instead of ellipsising it away', async () => {
    server.use(http.get(DEPLOYMENT_URL, () => HttpResponse.json(failedDeployment)));
    const user = userEvent.setup();
    renderTab(failedDeployment);

    expect(screen.queryByText(LONG_ERROR)).not.toBeInTheDocument();

    await user.click(await screen.findByText('Show more'));

    expect(screen.getByText('Show less')).toBeInTheDocument();
    expect(screen.getByText(LONG_ERROR)).toBeInTheDocument();
  });

  it.each([
    ['docker', 'Docker'],
    ['k8s', 'Kubernetes'],
    ['subprocess', 'Subprocess'],
  ])('names a %s deployment its runtime, since its name does not say', (mode, label) => {
    renderTab(deployment({ deployment_mode: mode as AgentDeployment['deployment_mode'] }));

    expect(screen.getByText(label)).toBeInTheDocument();
  });

  it('calls a deployment with no recorded runtime a subprocess, which is the default', () => {
    renderTab(deployment());

    expect(screen.getByText('Subprocess')).toBeInTheDocument();
  });

  it('names the image a deployment is running, since an agent has many over time', () => {
    renderTab({
      name: 'calculator-agent-1',
      workspace: 'default',
      status: 'running',
      image: 'nemo-agents/default/calculator-agent-9594db954f89:26.09.04',
    } as AgentDeployment);

    expect(
      screen.getByText('nemo-agents/default/calculator-agent-9594db954f89:26.09.04')
    ).toBeInTheDocument();
  });

  it('offers no error toggle when a deployment has not failed', () => {
    renderTab({
      name: 'calculator-agent-1',
      workspace: 'default',
      status: 'running',
      endpoint: 'http://localhost:9001',
    } as AgentDeployment);

    expect(screen.queryByText('Show more')).not.toBeInTheDocument();
  });
});
