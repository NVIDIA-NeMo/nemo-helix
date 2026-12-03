// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { getBaseModelsChangedQueryKey } from '@nemo/common/src/api/entity-store/useBaseModels';
import { DEFAULT_WORKSPACE } from '@nemo/common/src/models/constants';
import { getModelsListModelsQueryKey } from '@nemo/sdk/generated/platform/models';
import { InferenceProvidersDataView } from '@studio/components/dataViews/InferenceProvidersDataView';
import { PLATFORM_BASE_URL } from '@studio/constants/environment';
import { bedrockProvider } from '@studio/mocks/modelProviders';
import { server } from '@studio/mocks/node';
import { renderRoute, screen } from '@studio/tests/util/render';
import { QueryClient } from '@tanstack/react-query';
import { waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { http, HttpResponse } from 'msw';

vi.mock('use-debounce', () => ({
  useDebounce: (value: unknown) => [value, { cancel: () => {}, flush: () => {} }],
}));

const PROVIDERS_URL = `${PLATFORM_BASE_URL}/apis/models/v2/workspaces/:workspace/providers`;

const emptyProvidersPage = {
  data: [],
  pagination: {
    page: 1,
    page_size: 50,
    current_page_size: 0,
    total_pages: 0,
    total_results: 0,
  },
};

const provider = {
  name: 'test-provider',
  workspace: 'default',
  host_url: 'https://api.example.com',
  created_at: '2026-10-01T00:00:00Z',
  updated_at: '2026-10-01T00:00:00Z',
};

const providersPage = {
  data: [provider],
  pagination: {
    page: 1,
    page_size: 50,
    current_page_size: 1,
    total_pages: 1,
    total_results: 1,
  },
};

const captureRequests = () => {
  const requestUrls: string[] = [];
  server.use(
    http.get(PROVIDERS_URL, ({ request }) => {
      requestUrls.push(request.url);
      return HttpResponse.json(emptyProvidersPage);
    })
  );
  return requestUrls;
};

const renderDataView = (initialEntry: string) =>
  renderRoute(<InferenceProvidersDataView workspace="default" />, {
    history: initialEntry,
    routes: [
      {
        path: '/workspaces/:workspace/inference-providers',
        element: <InferenceProvidersDataView workspace="default" />,
      },
    ],
  });

describe('InferenceProvidersDataView', () => {
  afterEach(() => {
    server.resetHandlers();
    vi.restoreAllMocks();
  });

  it('sends no filter[ or search params on initial render', async () => {
    const requestUrls = captureRequests();
    renderDataView('/workspaces/default/inference-providers');

    await waitFor(() => expect(requestUrls.length).toBeGreaterThan(0));

    const keys = Array.from(new URL(requestUrls.at(-1)!).searchParams.keys());
    expect(keys.some((k) => k.startsWith('filter['))).toBe(false);
    expect(keys.some((k) => k === 'search' || k.startsWith('search['))).toBe(false);
  });

  it('sends filter[name][$like] when name search is active', async () => {
    const requestUrls = captureRequests();
    renderDataView('/workspaces/default/inference-providers?s=my-provider');

    await waitFor(() => {
      expect(requestUrls.some((u) => new URL(u).searchParams.has('filter[name][$like]'))).toBe(
        true
      );
    });

    const url = new URL(requestUrls.at(-1)!);
    expect(url.searchParams.get('filter[name][$like]')).toBe('my-provider');
    expect(url.searchParams.has('filter[name]')).toBe(false);
  });

  it('never emits a top-level search or search[ key', async () => {
    const requestUrls = captureRequests();
    renderDataView('/workspaces/default/inference-providers?s=foo');

    await waitFor(() => expect(requestUrls.length).toBeGreaterThan(0));

    for (const raw of requestUrls) {
      const params = new URL(raw).searchParams;
      expect(params.has('search')).toBe(false);
      expect(Array.from(params.keys()).some((k) => k.startsWith('search['))).toBe(false);
    }
  });

  it('explains which associated models are deleted with a provider', async () => {
    const user = userEvent.setup();
    server.use(http.get(PROVIDERS_URL, () => HttpResponse.json(providersPage)));
    renderDataView('/workspaces/default/inference-providers');

    await screen.findByText(provider.name);
    await user.click(screen.getByRole('button', { name: 'Open quick actions menu' }));
    const items = await screen.findAllByTestId('quick-actions-menu-item');
    expect(items.map((item) => item.textContent)).toEqual(['Edit', 'Delete']);
    expect(items.at(-1)).toHaveClass('nv-menu-item--danger');
    await user.click(await screen.findByRole('menuitem', { name: 'Delete' }));

    expect(
      await screen.findByRole('heading', { name: `Delete inference provider '${provider.name}'?` })
    ).toBeInTheDocument();
    expect(
      screen.getByText(
        'Its model entities are also deleted, unless another provider serves them or a model deployment uses this provider.'
      )
    ).toBeInTheDocument();
  });

  it('invalidates model catalog queries after deleting a provider', async () => {
    const user = userEvent.setup();
    const invalidateQueries = vi.spyOn(QueryClient.prototype, 'invalidateQueries');
    server.use(
      http.get(PROVIDERS_URL, () => HttpResponse.json(providersPage)),
      http.delete(`${PROVIDERS_URL}/:name`, () => new HttpResponse(null, { status: 204 }))
    );
    renderDataView('/workspaces/default/inference-providers');

    await screen.findByText(provider.name);
    await user.click(screen.getByRole('button', { name: 'Open quick actions menu' }));
    await user.click(await screen.findByRole('menuitem', { name: 'Delete' }));
    await user.click(await screen.findByRole('button', { name: 'Delete Inference Provider' }));

    await waitFor(() => {
      expect(invalidateQueries).toHaveBeenCalledWith({
        queryKey: getModelsListModelsQueryKey('default'),
      });
    });
    expect(invalidateQueries).toHaveBeenCalledWith({
      queryKey: getBaseModelsChangedQueryKey('default'),
    });
  });
});

it.each(['aws_bedrock_runtime', 'aws_bedrock_mantle'] as const)(
  'lists HTTP providers alongside %s while disabling only non-HTTP edit',
  async (backend_type) => {
    const aws = bedrockProvider({ backend_type });
    server.use(
      http.get(PROVIDERS_URL, () =>
        HttpResponse.json({
          ...providersPage,
          data: [
            provider,
            {
              ...provider,
              name: 'nested',
              host_url: null,
              backend_type: 'generic_http',
              backend_config: { host_url: 'https://nested.example' },
            },
            aws,
          ],
          pagination: { ...providersPage.pagination, current_page_size: 3, total_results: 3 },
        })
      )
    );
    renderDataView(`/workspaces/${DEFAULT_WORKSPACE}/inference-providers`);
    expect(await screen.findByText(aws.name)).toBeInTheDocument();
    expect(screen.getByText('https://api.example.com')).toBeInTheDocument();
    expect(screen.getByText('https://nested.example')).toBeInTheDocument();
    const user = userEvent.setup();
    const row = screen.getByRole('row', { name: /bedrock/ });
    expect(within(row).getAllByRole('cell')[1]).toHaveTextContent('-');
    await user.click(within(row).getByRole('button', { name: 'Open quick actions menu' }));
    expect(await within(row).findByRole('menuitem', { name: 'Edit' })).toBeDisabled();
    expect(within(row).getByRole('menuitem', { name: 'Delete' })).not.toBeDisabled();
    await user.keyboard('{Escape}');
    for (const name of ['test-provider', 'nested']) {
      const httpRow = screen.getByRole('row', { name: new RegExp(name) });
      await user.click(within(httpRow).getByRole('button', { name: 'Open quick actions menu' }));
      expect(await within(httpRow).findByRole('menuitem', { name: 'Edit' })).toBeEnabled();
      await user.keyboard('{Escape}');
    }
  }
);
