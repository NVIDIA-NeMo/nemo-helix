// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import {
  getBaseModelsQueryKeyPrefix,
  useBaseModelsCount,
} from '@nemo/common/src/api/entity-store/useBaseModels';
import { modelsListModels } from '@nemo/sdk/generated/platform/models';
import type { ModelEntity } from '@nemo/sdk/generated/platform/schema';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { act, renderHook, waitFor } from '@testing-library/react';
import type { ReactNode } from 'react';

vi.mock('@nemo/sdk/generated/platform/models', () => ({
  modelsListModels: vi.fn(),
}));

interface CatalogModel {
  name: string;
  fineTunable?: boolean;
}

interface ListParams {
  filter?: { fileset?: boolean; name?: { $in?: string[] } };
  page?: number;
  page_size?: number;
}

const models = (...names: string[]): CatalogModel[] => names.map((name) => ({ name }));

const fineTunable = (...names: string[]): CatalogModel[] =>
  names.map((name) => ({ name, fineTunable: true }));

const mockCatalog = (catalog: Record<string, CatalogModel[]>) => {
  vi.mocked(modelsListModels).mockImplementation(async (workspace, params) => {
    if (!(workspace in catalog)) {
      throw new Error(`no models in ${workspace}`);
    }
    const { filter, page = 1, page_size: pageSize = 100 } = (params ?? {}) as ListParams;
    const matches = catalog[workspace].filter(
      (model) =>
        (!filter?.fileset || model.fineTunable) &&
        (!filter?.name?.$in || filter.name.$in.includes(model.name))
    );
    const data = matches.slice((page - 1) * pageSize, page * pageSize);
    return {
      data: data.map(({ name }) => ({ name, workspace }) as ModelEntity),
      pagination: {
        page,
        page_size: pageSize,
        current_page_size: data.length,
        total_pages: Math.ceil(matches.length / pageSize),
        total_results: matches.length,
      },
    };
  });
};

const listCalls = (workspace: string) =>
  vi
    .mocked(modelsListModels)
    .mock.calls.filter(([name]) => name === workspace)
    .map(([, params]) => params as ListParams);

const createWrapper = () => {
  const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const wrapper = ({ children }: { children: ReactNode }) => (
    <QueryClientProvider client={queryClient}>{children}</QueryClientProvider>
  );
  return { queryClient, wrapper };
};

describe('useBaseModelsCount', () => {
  beforeEach(() => {
    vi.clearAllMocks();
  });

  it('adds the default workspace count to the workspace count', async () => {
    mockCatalog({ ws1: models('a'), default: models('b', 'c') });

    const { result } = renderHook(() => useBaseModelsCount({ workspace: 'ws1' }), createWrapper());

    await waitFor(() => expect(result.current).toBe(3));
  });

  it('counts a workspace model that shares a default model name once, like the list', async () => {
    mockCatalog({ ws1: models('a', 'b'), default: models('b', 'c') });

    const { result } = renderHook(() => useBaseModelsCount({ workspace: 'ws1' }), createWrapper());

    await waitFor(() => expect(result.current).toBe(3));
    expect(listCalls('default')).toContainEqual({
      filter: { base_model: false, name: { $in: ['a', 'b'] } },
      page_size: 1,
    });
  });

  it('only removes names the workspace has under the same filter', async () => {
    mockCatalog({
      ws1: models('x'),
      default: [...fineTunable('x', 'y'), ...models('z')],
    });
    const { wrapper } = createWrapper();

    const { result: all } = renderHook(() => useBaseModelsCount({ workspace: 'ws1' }), {
      wrapper,
    });
    const { result: fineTunableOnly } = renderHook(
      () => useBaseModelsCount({ workspace: 'ws1', filter: { fileset: true } }),
      { wrapper }
    );

    await waitFor(() => expect(all.current).toBe(3));
    await waitFor(() => expect(fineTunableOnly.current).toBe(2));
  });

  it('sends the workspace names to the default workspace in batches of 50', async () => {
    const names = Array.from(
      { length: 120 },
      (_, index) => `model-${String(index).padStart(3, '0')}`
    );
    mockCatalog({ ws1: models(...names), default: models(...names.slice(0, 60), 'only-default') });

    const { result } = renderHook(() => useBaseModelsCount({ workspace: 'ws1' }), createWrapper());

    await waitFor(() => expect(result.current).toBe(121));
    const batchSizes = listCalls('default')
      .map((params) => params.filter?.name?.$in?.length)
      .filter((size) => size !== undefined);
    expect(batchSizes).toEqual([50, 50, 20]);
  });

  it('sends at most 4 overlap batches at a time', async () => {
    const names = Array.from(
      { length: 400 },
      (_, index) => `model-${String(index).padStart(3, '0')}`
    );
    mockCatalog({ ws1: models(...names), default: models('only-default') });
    const listModels = vi.mocked(modelsListModels).getMockImplementation();
    let inFlight = 0;
    let maxInFlight = 0;
    vi.mocked(modelsListModels).mockImplementation(async (workspace, params) => {
      const isOverlapBatch = !!(params as ListParams | undefined)?.filter?.name?.$in;
      if (isOverlapBatch) {
        inFlight += 1;
        maxInFlight = Math.max(maxInFlight, inFlight);
        await new Promise((resolve) => setTimeout(resolve, 0));
      }
      try {
        return await listModels!(workspace, params);
      } finally {
        if (isOverlapBatch) {
          inFlight -= 1;
        }
      }
    });

    const { result } = renderHook(() => useBaseModelsCount({ workspace: 'ws1' }), createWrapper());

    await waitFor(() => expect(result.current).toBe(401));
    expect(listCalls('default').filter((params) => params.filter?.name?.$in)).toHaveLength(8);
    expect(maxInFlight).toBe(4);
  });

  it('reads every page of workspace names', async () => {
    const names = Array.from({ length: 1001 }, (_, index) => `model-${index}`);
    mockCatalog({ ws1: models(...names), default: models('only-default') });

    const { result } = renderHook(() => useBaseModelsCount({ workspace: 'ws1' }), createWrapper());

    await waitFor(() => expect(result.current).toBe(1002));
    expect(listCalls('ws1').map((params) => params.page)).toEqual([1, 2]);
  });

  it('asks only for the default count when it is the current workspace', async () => {
    mockCatalog({ default: models('a', 'b') });

    const { result } = renderHook(
      () => useBaseModelsCount({ workspace: 'default' }),
      createWrapper()
    );

    await waitFor(() => expect(result.current).toBe(2));
    expect(modelsListModels).toHaveBeenCalledTimes(1);
  });

  it('skips the overlap request when the workspace has no models', async () => {
    mockCatalog({ ws1: [], default: models('a', 'b') });

    const { result } = renderHook(() => useBaseModelsCount({ workspace: 'ws1' }), createWrapper());

    await waitFor(() => expect(result.current).toBe(2));
    expect(listCalls('default')).toHaveLength(1);
  });

  it('stays undefined when a workspace fails', async () => {
    mockCatalog({ default: models('a') });
    const { queryClient, wrapper } = createWrapper();

    const { result } = renderHook(() => useBaseModelsCount({ workspace: 'ws1' }), { wrapper });

    await waitFor(() => expect(modelsListModels).toHaveBeenCalledTimes(2));
    await waitFor(() => expect(queryClient.isFetching()).toBe(0));
    expect(result.current).toBeUndefined();
  });

  it('fetches nothing while disabled', () => {
    mockCatalog({ ws1: models('a'), default: models('b') });

    const { result } = renderHook(
      () => useBaseModelsCount({ workspace: 'ws1', enabled: false }),
      createWrapper()
    );

    expect(result.current).toBeUndefined();
    expect(modelsListModels).not.toHaveBeenCalled();
  });

  it('recounts the overlap when the default workspace is invalidated', async () => {
    mockCatalog({ ws1: models('a', 'b'), default: models('b', 'c') });
    const { queryClient, wrapper } = createWrapper();

    const { result } = renderHook(() => useBaseModelsCount({ workspace: 'ws1' }), { wrapper });
    await waitFor(() => expect(result.current).toBe(3));

    mockCatalog({ ws1: models('a', 'b'), default: models('c', 'd') });
    await act(() =>
      queryClient.invalidateQueries({ queryKey: getBaseModelsQueryKeyPrefix('default') })
    );

    await waitFor(() => expect(result.current).toBe(4));
    expect(listCalls('default')).toHaveLength(4);
  });
});
