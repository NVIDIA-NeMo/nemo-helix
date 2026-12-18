// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { useModelsDeleteModel } from '@nemo/sdk/generated/platform/models';
import type { Adapter, ModelEntity } from '@nemo/sdk/generated/platform/schema';
import { ROUTES } from '@studio/constants/routes';
import type { DeploymentIndicatorState } from '@studio/hooks/useModelDeploymentStatuses';
import {
  DetailsActions,
  type DetailsActionsProps,
} from '@studio/routes/ModelDetailRoute/DetailsTab/DetailsActions';
import { renderRoute, screen, waitFor, within } from '@studio/tests/util/render';
import userEvent from '@testing-library/user-event';

const mockEnvironment = vi.hoisted(() => ({ customizerEnabled: true }));
const mockNavigate = vi.hoisted(() => vi.fn());

vi.mock('@studio/constants/environment', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@studio/constants/environment')>()),
  get CUSTOMIZER_ENABLED() {
    return mockEnvironment.customizerEnabled;
  },
}));
vi.mock('react-router', async (importOriginal) => ({
  ...(await importOriginal<typeof import('react-router')>()),
  useNavigate: () => mockNavigate,
}));
vi.mock('@nemo/sdk/generated/platform/models');

const model = { name: 'my-model', workspace: 'default', fileset: 'ws/weights' } as ModelEntity;

const served: DeploymentIndicatorState = { kind: 'served', hasDeployment: true };
const notDeployed: DeploymentIndicatorState = { kind: 'not-deployed' };

const render = (props: Partial<DetailsActionsProps> = {}) =>
  renderRoute(undefined, {
    history: '/workspaces/ws/base-models/my-model',
    routes: [
      {
        path: ROUTES.workspace.baseModelsModel,
        element: (
          <DetailsActions
            model={model}
            adapter={null}
            parent="catalog"
            baseDeployment={served}
            runEvaluationRoute="/run-eval"
            {...props}
          />
        ),
      },
    ],
  });

describe('DetailsActions', () => {
  const deleteModel = vi.fn().mockResolvedValue(undefined);

  beforeEach(() => {
    mockEnvironment.customizerEnabled = true;
    vi.mocked(useModelsDeleteModel).mockReturnValue({
      mutateAsync: deleteModel,
    } as unknown as ReturnType<typeof useModelsDeleteModel>);
  });

  it('opens a served model in the Playground', async () => {
    render({ model: { ...model, model_providers: ['default/provider'] } });

    expect(await screen.findByRole('link', { name: 'Open in Playground' })).toHaveAttribute(
      'href',
      '/workspaces/default/playground?model=default%2Fmy-model'
    );
  });

  it('offers Deploy instead of Customize until the model is deployed', async () => {
    render({ baseDeployment: notDeployed });

    expect(await screen.findByRole('button', { name: 'Deploy' })).toBeInTheDocument();
    expect(screen.queryByText('Customize')).not.toBeInTheDocument();
    expect(screen.queryByRole('link', { name: 'Open in Playground' })).not.toBeInTheDocument();
  });

  it("deploys an adapter's base model, without the Playground or Customize", async () => {
    const adapter = { name: 'my-adapter', workspace: 'default' } as Adapter;
    render({
      model: { ...model, model_providers: ['default/provider'] },
      adapter,
      baseDeployment: notDeployed,
    });

    expect(await screen.findByRole('button', { name: 'Deploy base model' })).toBeInTheDocument();
    expect(screen.getByRole('link', { name: 'Run Evaluation' })).toHaveAttribute(
      'href',
      '/run-eval'
    );
    expect(screen.queryByRole('link', { name: 'Open in Playground' })).not.toBeInTheDocument();
    expect(screen.queryByText('Customize')).not.toBeInTheDocument();
  });

  it('keeps Customize and Delete to the catalog', async () => {
    render({ model: { ...model, base_model: 'default/base' }, parent: 'fine-tuning' });

    expect(await screen.findByRole('link', { name: 'Run Evaluation' })).toBeInTheDocument();
    expect(screen.queryByText('Customize')).not.toBeInTheDocument();
    expect(screen.queryByRole('button', { name: 'More actions' })).not.toBeInTheDocument();
  });

  it('links to the fine-tuning form in the workspace being viewed', async () => {
    render();

    expect(await screen.findByRole('link', { name: 'Customize' })).toHaveAttribute(
      'href',
      expect.stringContaining('/workspaces/ws/fine-tune/new')
    );
  });

  it('disables customize for a model without weights', async () => {
    render({ model: { ...model, fileset: undefined } });

    expect(await screen.findByRole('button', { name: 'Customize' })).toBeDisabled();
  });

  it('hides customize when fine-tuning is off', async () => {
    mockEnvironment.customizerEnabled = false;
    render();

    expect(await screen.findByRole('button', { name: 'More actions' })).toBeInTheDocument();
    expect(screen.queryByText('Customize')).not.toBeInTheDocument();
  });

  it('withholds delete while a provider serves the model', async () => {
    render({ model: { ...model, model_providers: ['default/provider'] } });

    await screen.findByRole('link', { name: 'Customize' });
    expect(screen.queryByRole('button', { name: 'More actions' })).not.toBeInTheDocument();
  });

  it('deletes the model from the overflow menu and returns to the catalog', async () => {
    render();

    await userEvent.click(await screen.findByRole('button', { name: 'More actions' }));
    await userEvent.click(await screen.findByRole('menuitem', { name: 'Delete' }));
    const dialog = await screen.findByRole('dialog');
    expect(
      within(dialog).getByRole('heading', { name: "Delete model 'my-model'?" })
    ).toBeInTheDocument();
    await userEvent.click(within(dialog).getByRole('button', { name: 'Delete Model' }));

    expect(deleteModel).toHaveBeenCalledWith({ workspace: 'default', name: 'my-model' });
    await waitFor(() =>
      expect(mockNavigate).toHaveBeenCalledWith('/workspaces/ws/base-models', { replace: true })
    );
  });
});
