// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { DEFAULT_WORKSPACE } from '@nemo/common/src/models/constants';
import type { ModelEntity } from '@nemo/sdk/generated/platform/schema';
import { PLATFORM_BASE_URL } from '@studio/constants/environment';
import { ROUTES } from '@studio/constants/routes';
import { entityStoreBaseModel1 } from '@studio/mocks/entity-store/models';
import { server } from '@studio/mocks/node';
import { WorkspaceBaseModelsRoute } from '@studio/routes/WorkspaceBaseModelsRoute';
import { LOCATION_DISPLAY_TEST_ID } from '@studio/tests/util/constants';
import { LocationDisplay } from '@studio/tests/util/LocationDisplay';
import { renderRoute, screen } from '@studio/tests/util/render';
import userEvent from '@testing-library/user-event';
import { http, HttpResponse } from 'msw';

vi.mock('@studio/constants/environment', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@studio/constants/environment')>()),
  CUSTOMIZER_ENABLED: true,
}));

vi.mock('@studio/components/BaseModelCard', () => ({
  BaseModelCard: ({ model }: { model: ModelEntity }) => <div>{model.name}</div>,
}));

vi.mock('@studio/components/VirtualizedCardGrid', () => ({
  VirtualizedCardGrid: <T,>({
    items,
    renderCard,
    getItemKey,
  }: {
    items: T[];
    renderCard: (item: T) => React.ReactNode;
    getItemKey: (item: T) => string;
  }) => (
    <>
      {items.map((item) => (
        <div key={getItemKey(item)}>{renderCard(item)}</div>
      ))}
    </>
  ),
}));

const fineTunableModel = {
  ...entityStoreBaseModel1,
  id: 'model-fine-tunable',
  name: 'fine-tunable-model',
  fileset: 'default/fine-tunable-model',
} as ModelEntity;

const renderCatalog = (search = '', workspace = DEFAULT_WORKSPACE) =>
  renderRoute(undefined, {
    history: `/workspaces/${workspace}/base-models${search}`,
    routes: [
      {
        path: ROUTES.workspace.baseModels,
        element: (
          <>
            <WorkspaceBaseModelsRoute />
            <LocationDisplay />
          </>
        ),
      },
    ],
  });

describe('Model Catalog Fine-tunable tab', () => {
  beforeEach(() => {
    server.use(
      http.get(
        `${PLATFORM_BASE_URL}/apis/models/v2/workspaces/:workspace/models`,
        ({ request }) => {
          const { searchParams } = new URL(request.url);
          const name = searchParams.get('filter[name][$like]');
          const names = searchParams.getAll('filter[name][$in]');
          const models =
            searchParams.get('filter[fileset]') === 'true'
              ? [fineTunableModel]
              : [entityStoreBaseModel1, fineTunableModel];
          const matches = models.filter(
            (model) =>
              (!name || model.name.includes(name)) &&
              (names.length === 0 || names.includes(model.name))
          );
          const pageSize = Number(searchParams.get('page_size')) || matches.length;
          return HttpResponse.json({
            data: matches.slice(0, pageSize),
            pagination: {
              page: 1,
              page_size: pageSize,
              current_page_size: Math.min(pageSize, matches.length),
              total_pages: 1,
              total_results: matches.length,
            },
          });
        }
      )
    );
  });

  it('switches between all models and fine-tunable models', async () => {
    const user = userEvent.setup();
    renderCatalog();

    expect(await screen.findByText(entityStoreBaseModel1.name)).toBeInTheDocument();
    expect(screen.getByRole('tab', { name: /^All/ })).toHaveAttribute('aria-selected', 'true');

    await user.click(screen.getByRole('tab', { name: /^Fine-tunable/ }));

    expect(await screen.findByText(fineTunableModel.name)).toBeInTheDocument();
    expect(screen.queryByText(entityStoreBaseModel1.name)).not.toBeInTheDocument();
    expect(screen.getByRole('tab', { name: /^Fine-tunable/ })).toHaveAttribute(
      'aria-selected',
      'true'
    );
    expect(screen.getByTestId(LOCATION_DISPLAY_TEST_ID)).toHaveTextContent('tab=fine-tunable');

    await user.click(screen.getByRole('tab', { name: /^All/ }));

    expect(await screen.findByText(entityStoreBaseModel1.name)).toBeInTheDocument();
    expect(screen.getByTestId(LOCATION_DISPLAY_TEST_ID)).not.toHaveTextContent('tab=');
  });

  it('opens on the Fine-tunable tab from the URL', async () => {
    renderCatalog('?tab=fine-tunable');

    expect(await screen.findByText(fineTunableModel.name)).toBeInTheDocument();
    expect(screen.queryByText(entityStoreBaseModel1.name)).not.toBeInTheDocument();
    expect(screen.getByRole('tab', { name: /^Fine-tunable/ })).toHaveAttribute(
      'aria-selected',
      'true'
    );
  });

  it('returns to All with no search when Clear Filters empties the Fine-tunable tab', async () => {
    const user = userEvent.setup();
    renderCatalog('?tab=fine-tunable&s=missing');

    await user.click(await screen.findByRole('button', { name: 'Clear Filters' }));

    expect(await screen.findByText(entityStoreBaseModel1.name)).toBeInTheDocument();
    expect(screen.getByRole('tab', { name: /^All/ })).toHaveAttribute('aria-selected', 'true');
    const location = screen.getByTestId(LOCATION_DISPLAY_TEST_ID);
    expect(location).not.toHaveTextContent('tab=');
    expect(location).not.toHaveTextContent('s=missing');
  });

  it('counts the models on each tab', async () => {
    renderCatalog();

    expect(await screen.findByRole('tab', { name: 'All (2)' })).toBeInTheDocument();
    expect(await screen.findByRole('tab', { name: 'Fine-tunable (1)' })).toBeInTheDocument();
  });

  it('keeps the tab counts while a search narrows the list', async () => {
    renderCatalog(`?s=${fineTunableModel.name}`);

    expect(await screen.findByText(fineTunableModel.name)).toBeInTheDocument();
    expect(screen.queryByText(entityStoreBaseModel1.name)).not.toBeInTheDocument();
    expect(await screen.findByRole('tab', { name: 'All (2)' })).toBeInTheDocument();
    expect(screen.getByRole('tab', { name: 'Fine-tunable (1)' })).toBeInTheDocument();
  });

  it('counts another workspace together with default from the API total', async () => {
    const workspaceModel = { ...entityStoreBaseModel1, id: 'model-ws1', name: 'ws1-model' };
    const shadowingModel = {
      ...entityStoreBaseModel1,
      id: 'model-ws1-shadow',
      name: fineTunableModel.name,
    };
    server.use(
      http.get(`${PLATFORM_BASE_URL}/apis/models/v2/workspaces/-/models`, ({ request }) => {
        const { searchParams } = new URL(request.url);
        if (
          searchParams.get('workspaces') !== `ws1,${DEFAULT_WORKSPACE}` ||
          searchParams.get('distinct_on') !== 'name'
        ) {
          return HttpResponse.json(
            { detail: 'expected default, distinct on name' },
            { status: 400 }
          );
        }
        const fineTunableOnly = searchParams.get('filter[fileset]') === 'true';
        const workspaceModels = fineTunableOnly ? [] : [workspaceModel, shadowingModel];
        const defaultModels = fineTunableOnly
          ? [fineTunableModel]
          : [entityStoreBaseModel1, fineTunableModel];
        const workspaceNames = new Set(workspaceModels.map((model) => model.name));
        const models = [
          ...workspaceModels,
          ...defaultModels.filter((model) => !workspaceNames.has(model.name)),
        ];
        return HttpResponse.json({
          data: models,
          pagination: {
            page: 1,
            page_size: models.length,
            current_page_size: models.length,
            total_pages: 1,
            total_results: models.length,
          },
        });
      })
    );

    renderCatalog('', 'ws1');

    expect(await screen.findByRole('tab', { name: 'All (3)' })).toBeInTheDocument();
    expect(await screen.findByRole('tab', { name: 'Fine-tunable (1)' })).toBeInTheDocument();
    expect(await screen.findAllByText(fineTunableModel.name)).toHaveLength(1);
  });
});
