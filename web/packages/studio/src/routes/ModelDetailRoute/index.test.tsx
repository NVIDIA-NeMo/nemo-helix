// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import type { Adapter, ModelEntity } from '@nemo/sdk/generated/platform/schema';
import { usePageCommands } from '@studio/components/CommandPalette/pageCommands';
import { ROUTES } from '@studio/constants/routes';
import { useCustomizationJob } from '@studio/hooks/useCustomizationJob';
import { type ModelLineage, useModelLineage } from '@studio/hooks/useModelLineage';
import { useBreadcrumbs } from '@studio/providers/breadcrumbs/useBreadcrumbs';
import { ModelDetailRoute } from '@studio/routes/ModelDetailRoute';
import { renderRoute } from '@studio/tests/util/render';
import { act, screen } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { useLocation } from 'react-router';

vi.mock('@studio/hooks/useModelLineage', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@studio/hooks/useModelLineage')>()),
  useModelLineage: vi.fn(),
}));
vi.mock('@studio/hooks/useCustomizationJob');
vi.mock('@studio/components/CommandPalette/pageCommands', () => ({ usePageCommands: vi.fn() }));
vi.mock('@studio/constants/environment', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@studio/constants/environment')>()),
  CUSTOMIZER_ENABLED: true,
}));
vi.mock('@studio/providers/breadcrumbs/useBreadcrumbs', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@studio/providers/breadcrumbs/useBreadcrumbs')>()),
  useBreadcrumbs: vi.fn(),
}));
vi.mock('@studio/routes/ModelDetailRoute/DetailsTab/DetailsActions', () => ({
  DetailsActions: () => <button type="button">details actions</button>,
}));
vi.mock('@studio/routes/ModelDetailRoute/DetailsTab', () => ({
  DetailsTab: () => <div>details content</div>,
}));
vi.mock('@studio/routes/ModelDetailRoute/FilesTab', () => ({
  FilesTab: () => <div>files content</div>,
}));
vi.mock('@studio/routes/ModelDetailRoute/DeploymentTab', () => ({
  DeploymentTab: () => <div>deployment content</div>,
}));
vi.mock('@studio/routes/ModelDetailRoute/DeploymentTab/DeploymentActions', () => ({
  DeploymentActions: () => <button type="button">deployment actions</button>,
}));
vi.mock('@studio/routes/ModelDetailRoute/AdaptersTab', () => ({
  AdaptersTab: () => <div>adapters content</div>,
}));
vi.mock('@studio/components/dataViews/EvaluationResultsDataView', () => ({
  EvaluationResultsDataView: ({ targetModelName }: { targetModelName?: string }) => (
    <div>evaluations for {targetModelName}</div>
  ),
}));
vi.mock('@studio/components/CustomizationOverview', () => ({
  CustomizationOverview: () => <div>training content</div>,
}));
vi.mock('@studio/routes/CustomizationJobDetailsRoute/LogsTab', () => ({ LogsTab: () => <div /> }));

const adapter = { name: 'my-adapter', workspace: 'ws', finetuning_type: 'lora' } as Adapter;
const model = {
  name: 'my-model',
  workspace: 'ws',
  base_model: 'ws/base',
  finetuning_type: 'lora',
  adapters: [adapter],
} as ModelEntity;

const mockLineage = (overrides: Partial<ModelLineage> = {}) =>
  vi.mocked(useModelLineage).mockReturnValue({
    model,
    adapter: null,
    isLoading: false,
    isError: false,
    isAdapterMissing: false,
    job: { jobName: 'job-1', workspace: 'ws', isLoading: false },
    fileset: null,
    deployment: { kind: 'not-deployed' },
    baseDeployment: { kind: 'not-deployed' },
    ...overrides,
  });

// The route's own commands; DetailPageLayout registers the tab commands separately.
const modelActions = () =>
  vi
    .mocked(usePageCommands)
    .mock.calls.map(([actions]) => actions)
    .findLast((actions) => actions.some((a) => a.id.startsWith('model.'))) ?? [];
const enabledModelIds = () =>
  modelActions()
    .filter((a) => a.enabled !== false)
    .map((a) => a.id);

const LocationProbe = () => {
  const location = useLocation();
  return (
    <div data-testid="location">
      {location.pathname}
      {location.search}
    </div>
  );
};

const renderPage = (path: string) =>
  renderRoute(undefined, {
    history: path,
    routes: [
      { path: ROUTES.workspace.modelDetail, element: <ModelDetailRoute /> },
      { path: ROUTES.workspace.modelAdapterDetail, element: <ModelDetailRoute /> },
      { path: ROUTES.workspace.baseModelsModel, element: <ModelDetailRoute parent="catalog" /> },
      { path: '*', element: <LocationProbe /> },
    ],
  });

describe('ModelDetailRoute', () => {
  beforeEach(() => {
    vi.mocked(useCustomizationJob).mockReturnValue({
      job: undefined,
    } as unknown as ReturnType<typeof useCustomizationJob>);
  });

  it('shows the model with its tabs, opening on Details', async () => {
    mockLineage();
    renderPage('/workspaces/ws/fine-tune/models/my-model');

    expect(await screen.findByTestId('nv-page-header-heading')).toHaveTextContent('my-model');
    const tabNames = [
      'Details',
      'Adapters',
      'Evaluations',
      'Files',
      'Deployment',
      'Training',
      'Logs',
    ];
    for (const name of tabNames) {
      expect(screen.getByRole('tab', { name })).toBeInTheDocument();
    }
    expect(screen.getAllByRole('tab')).toHaveLength(7);
    expect(screen.getByText('details content')).toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'details actions' })).toBeInTheDocument();
  });

  it('copies the name code sends to the model', async () => {
    mockLineage({ adapter });
    renderPage('/workspaces/ws/fine-tune/models/my-model/adapters/my-adapter');

    expect(
      await screen.findByRole('button', { name: 'Copy model name for inference' })
    ).toHaveAttribute('title', 'Copy ws/my-model&adapters/ws/my-adapter');
  });

  it('lists the adapters of a base model on their own tab', async () => {
    mockLineage({ model: { ...model, base_model: undefined } as ModelEntity });
    renderPage('/workspaces/ws/fine-tune/models/my-model/adapters');

    expect(await screen.findByText('adapters content')).toBeInTheDocument();
    expect(screen.getByRole('tab', { name: 'Adapters' })).toHaveAttribute('aria-selected', 'true');
  });

  it('has no Adapters tab on a fine-tuned model without adapters', async () => {
    mockLineage({ model: { ...model, adapters: [] } as ModelEntity });
    renderPage('/workspaces/ws/fine-tune/models/my-model');

    await screen.findByTestId('nv-page-header-heading');
    expect(screen.queryByRole('tab', { name: 'Adapters' })).not.toBeInTheDocument();
  });

  it('has no Adapters tab on an adapter', async () => {
    mockLineage({ adapter });
    renderPage('/workspaces/ws/fine-tune/models/my-model/adapters/my-adapter');

    await screen.findByTestId('nv-page-header-heading');
    expect(screen.queryByRole('tab', { name: 'Adapters' })).not.toBeInTheDocument();
  });

  it('lands an old Chat tab link on Details, where the chat now lives', async () => {
    mockLineage();
    renderPage('/workspaces/ws/fine-tune/models/my-model/chat');

    expect(await screen.findByText('details content')).toBeInTheDocument();
  });

  it('opens the tab named in the URL, with its actions', async () => {
    mockLineage();
    renderPage('/workspaces/ws/fine-tune/models/my-model/training');

    expect(await screen.findByText('training content')).toBeInTheDocument();
    expect(screen.getByRole('link', { name: 'Open Job' })).toHaveAttribute(
      'href',
      expect.stringContaining('/fine-tune/jobs/job-1')
    );
  });

  it('links out to the fileset from the Files tab', async () => {
    mockLineage({ fileset: { workspace: 'files-ws', name: 'weights' } });
    renderPage('/workspaces/ws/fine-tune/models/my-model/files');

    expect(await screen.findByText('files content')).toBeInTheDocument();
    expect(screen.getByRole('link', { name: 'Open Fileset' })).toHaveAttribute(
      'href',
      expect.stringContaining('weights')
    );
  });

  it('keeps the Files tab without a fileset, with nothing to open', async () => {
    mockLineage({ fileset: null });
    renderPage('/workspaces/ws/fine-tune/models/my-model/files');

    expect(await screen.findByText('files content')).toBeInTheDocument();
    expect(screen.queryByRole('link', { name: 'Open Fileset' })).not.toBeInTheDocument();
  });

  it('moves between tabs through the URL path', async () => {
    mockLineage();
    renderPage('/workspaces/ws/fine-tune/models/my-model');

    await userEvent.click(await screen.findByRole('tab', { name: 'Deployment' }));
    expect(await screen.findByText('deployment content')).toBeInTheDocument();

    await userEvent.click(screen.getByRole('tab', { name: 'Details' }));
    expect(await screen.findByText('details content')).toBeInTheDocument();
  });

  it('puts the deployment actions in the page header on the Deployment tab only', async () => {
    mockLineage();
    renderPage('/workspaces/ws/fine-tune/models/my-model/deployment');

    expect(await screen.findByText('deployment content')).toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'deployment actions' })).toBeInTheDocument();
  });

  it('leaves the deployment actions off other tabs', async () => {
    mockLineage();
    renderPage('/workspaces/ws/fine-tune/models/my-model');

    expect(await screen.findByText('details content')).toBeInTheDocument();
    expect(screen.queryByRole('button', { name: 'deployment actions' })).not.toBeInTheDocument();
  });

  it('disables the job tabs while the job lookup runs', async () => {
    mockLineage({ job: { jobName: undefined, workspace: 'ws', isLoading: true } });
    renderPage('/workspaces/ws/fine-tune/models/my-model');

    expect(await screen.findByRole('tab', { name: 'Training' })).toBeDisabled();
    expect(screen.getByRole('tab', { name: 'Logs' })).toBeDisabled();
  });

  it('drops the job tabs when no job is found, falling back to Details', async () => {
    mockLineage({ job: { jobName: undefined, workspace: 'ws', isLoading: false } });
    renderPage('/workspaces/ws/fine-tune/models/my-model/training');

    expect(await screen.findByText('details content')).toBeInTheDocument();
    expect(screen.queryByRole('tab', { name: 'Training' })).not.toBeInTheDocument();
  });

  it("lists only this model's evaluations, with a run action that pre-selects it", async () => {
    mockLineage();
    renderPage('/workspaces/ws/fine-tune/models/my-model/evaluations');

    expect(await screen.findByText('evaluations for my-model')).toBeInTheDocument();
    expect(screen.getByRole('link', { name: 'Run Evaluation' })).toHaveAttribute(
      'href',
      '/workspaces/ws/evaluation/new?model=ws%2Fmy-model'
    );
  });

  it("lists an adapter's own evaluations, not its base model's", async () => {
    mockLineage({ adapter });
    renderPage('/workspaces/ws/fine-tune/models/my-model/adapters/my-adapter/evaluations');

    // The composite the run actually stores in `spec.target.name` -- matching on
    // the adapter's bare name would list nothing while looking correct.
    expect(
      await screen.findByText('evaluations for my-model&adapters/ws/my-adapter')
    ).toBeInTheDocument();
  });

  it('pre-selects the adapter when running an evaluation from its page', async () => {
    mockLineage({ adapter });
    renderPage('/workspaces/ws/fine-tune/models/my-model/adapters/my-adapter/evaluations');

    expect(await screen.findByRole('link', { name: 'Run Evaluation' })).toHaveAttribute(
      'href',
      '/workspaces/ws/evaluation/new?model=ws%2Fmy-model%3A%3Amy-adapter'
    );
  });

  it('shows an adapter under its own name', async () => {
    mockLineage({ adapter });
    renderPage('/workspaces/ws/fine-tune/models/my-model/adapters/my-adapter');

    expect(await screen.findByTestId('nv-page-header-heading')).toHaveTextContent('my-adapter');
    expect(screen.getByRole('link', { name: 'Base model: my-model' })).toHaveAttribute(
      'href',
      '/workspaces/ws/fine-tune/models/my-model'
    );
    expect(useBreadcrumbs).toHaveBeenLastCalledWith({
      items: [
        { href: '/workspaces/ws/fine-tune/models', slotLabel: 'Fine-tuning' },
        { href: '/workspaces/ws/fine-tune/models/my-model/adapters', slotLabel: 'my-model' },
        { slotLabel: 'my-adapter' },
      ],
    });
  });

  it('reports a model that cannot be loaded', async () => {
    mockLineage({ model: undefined, isError: true });
    renderPage('/workspaces/ws/fine-tune/models/my-model');

    expect(await screen.findByText('Model not found')).toBeInTheDocument();
  });

  it('reports an adapter the model does not have', async () => {
    mockLineage({ isAdapterMissing: true });
    renderPage('/workspaces/ws/fine-tune/models/my-model/adapters/missing');

    expect(await screen.findByText('Adapter not found')).toBeInTheDocument();
  });

  describe('under the Model Catalog', () => {
    const baseModel = { name: 'my-model', workspace: 'ws' } as ModelEntity;

    it('sits under the Model Catalog breadcrumb', async () => {
      mockLineage({
        model: baseModel,
        job: { jobName: undefined, workspace: 'ws', isLoading: false },
      });
      renderPage('/workspaces/ws/base-models/my-model');

      await screen.findByTestId('nv-page-header-heading');
      expect(useBreadcrumbs).toHaveBeenLastCalledWith({
        items: [
          { href: '/workspaces/ws/base-models', slotLabel: 'Model Catalog' },
          { slotLabel: 'my-model' },
        ],
      });
    });

    it('lists the adapters trained on it', async () => {
      mockLineage({ model: baseModel });
      renderPage('/workspaces/ws/base-models/my-model/adapters');

      expect(await screen.findByText('adapters content')).toBeInTheDocument();
    });

    it('opens the tab named in the catalog URL', async () => {
      mockLineage({ model: baseModel });
      renderPage('/workspaces/ws/base-models/my-model/deployment');

      expect(await screen.findByText('deployment content')).toBeInTheDocument();
    });

    it('looks the model up in the default workspace too', async () => {
      mockLineage({ model: baseModel });
      renderPage('/workspaces/ws/base-models/my-model');

      await screen.findByTestId('nv-page-header-heading');
      expect(useModelLineage).toHaveBeenLastCalledWith('ws', 'my-model', undefined, {
        fallbackWorkspace: 'default',
      });
    });
  });

  describe('palette commands', () => {
    beforeEach(() => {
      vi.mocked(usePageCommands).mockClear();
    });

    it('offers the header actions from any tab', async () => {
      mockLineage({ fileset: { workspace: 'files-ws', name: 'weights' } });
      renderPage('/workspaces/ws/fine-tune/models/my-model');

      await screen.findByText('details content');
      expect(enabledModelIds()).toEqual([
        'model.deploy',
        'model.run-evaluation',
        'model.open-fileset',
        'model.open-job',
      ]);
      expect(modelActions().find((a) => a.id === 'model.deploy')?.title).toBe('Deploy model');
    });

    it('runs an evaluation pre-set to the model, like the header button', async () => {
      mockLineage();
      renderPage('/workspaces/ws/fine-tune/models/my-model');

      await screen.findByText('details content');
      await act(async () =>
        modelActions()
          .find((a) => a.id === 'model.run-evaluation')!
          .perform()
      );

      expect(await screen.findByTestId('location')).toHaveTextContent(
        '/workspaces/ws/evaluation/new?model=ws%2Fmy-model'
      );
    });

    it('opens the deployment wizard for the model', async () => {
      mockLineage();
      renderPage('/workspaces/ws/fine-tune/models/my-model');

      await screen.findByText('details content');
      await act(async () =>
        modelActions()
          .find((a) => a.id === 'model.deploy')!
          .perform()
      );

      expect(await screen.findByTestId('location')).toHaveTextContent(
        '/workspaces/ws/deployments/~new?model=ws%2Fmy-model'
      );
    });

    it('withholds deploy while the model is served', async () => {
      mockLineage({
        fileset: null,
        job: { jobName: undefined, workspace: 'ws', isLoading: false },
        baseDeployment: { kind: 'served', hasDeployment: true, deploymentRef: 'ws/dep' },
      });
      renderPage('/workspaces/ws/fine-tune/models/my-model');

      await screen.findByText('details content');
      expect(enabledModelIds()).toEqual(['model.run-evaluation']);
    });

    it('offers customize from the catalog for a fine-tunable model', async () => {
      mockLineage({
        model: { name: 'my-model', workspace: 'ws', fileset: 'ws/weights' } as ModelEntity,
        job: { jobName: undefined, workspace: 'ws', isLoading: false },
      });
      renderPage('/workspaces/ws/base-models/my-model');

      await screen.findByTestId('nv-page-header-heading');
      expect(enabledModelIds()).toContain('model.customize');
    });

    it('offers nothing while the model fails to load', async () => {
      mockLineage({ model: undefined, isError: true });
      renderPage('/workspaces/ws/fine-tune/models/my-model');

      await screen.findByText('Model not found');
      expect(enabledModelIds()).toEqual([]);
    });
  });

  it('sits under the Fine-tuning breadcrumb', async () => {
    mockLineage();
    renderPage('/workspaces/ws/fine-tune/models/my-model');

    await screen.findByTestId('nv-page-header-heading');
    expect(useBreadcrumbs).toHaveBeenLastCalledWith({
      items: [
        { href: '/workspaces/ws/fine-tune/models', slotLabel: 'Fine-tuning' },
        { slotLabel: 'my-model' },
      ],
    });
  });
});
