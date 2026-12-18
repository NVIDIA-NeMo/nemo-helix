// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import {
  getBaseModelsChangedQueryKey,
  getBaseModelsQueryKeyPrefix,
  useBaseModels,
  useBaseModelsCount,
} from '@nemo/common/src/api/entity-store/useBaseModels';
import { modelsListModels } from '@nemo/sdk/generated/platform/models';
import type { ModelEntity, ModelEntitysPage } from '@nemo/sdk/generated/platform/schema';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { act, renderHook, waitFor } from '@testing-library/react';
import type { ReactNode } from 'react';

vi.mock('@nemo/sdk/generated/platform/models', () => ({ modelsListModels: vi.fn() }));

const mockListModels = vi.mocked(modelsListModels);

const createWrapper = () => {
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false, gcTime: 0 } },
  });
  const wrapper = ({ children }: { children: ReactNode }) => (
    <QueryClientProvider client={queryClient}>{children}</QueryClientProvider>
  );
  return { queryClient, wrapper };
};

const makeModel = (name: string, workspace: string): ModelEntity =>
  ({ id: name, name, workspace }) as ModelEntity;

const makePage = (data: ModelEntity[], page: number, totalPages: number, total: number) =>
  ({
    data,
    pagination: { page, total_pages: totalPages, total_results: total },
  }) as ModelEntitysPage;

beforeEach(() => {
  mockListModels.mockReset();
});

describe('useBaseModels', () => {
  const renderBaseModels = (workspace: string) =>
    renderHook(() => useBaseModels({ workspace }), createWrapper());

  it('lists the workspace together with default in one request', async () => {
    mockListModels.mockResolvedValue(
      makePage([makeModel('own', 'ws1'), makeModel('shared', 'default')], 1, 1, 2)
    );

    const { result } = renderBaseModels('ws1');

    await waitFor(() => expect(result.current.models).toHaveLength(2));
    expect(mockListModels).toHaveBeenCalledTimes(1);
    expect(mockListModels).toHaveBeenCalledWith(
      'ws1',
      expect.objectContaining({ include_workspaces: 'default', unique_by: 'name' })
    );
  });

  it('does not include default twice when listing default', async () => {
    mockListModels.mockResolvedValue(makePage([makeModel('base', 'default')], 1, 1, 1));

    const { result } = renderBaseModels('default');

    await waitFor(() => expect(result.current.models).toHaveLength(1));
    expect(mockListModels).toHaveBeenCalledWith(
      'default',
      expect.not.objectContaining({ include_workspaces: expect.anything() })
    );
  });

  it('appends the next page in API order', async () => {
    mockListModels
      .mockResolvedValueOnce(makePage([makeModel('a', 'ws1')], 1, 2, 2))
      .mockResolvedValueOnce(makePage([makeModel('b', 'default')], 2, 2, 2));

    const { result } = renderBaseModels('ws1');
    await waitFor(() => expect(result.current.hasNextPage).toBe(true));

    await act(() => result.current.fetchNextPage());

    await waitFor(() => expect(result.current.models.map((m) => m.name)).toEqual(['a', 'b']));
    expect(result.current.hasNextPage).toBe(false);
  });
});

describe('useBaseModelsCount', () => {
  it('reads the deduped total from one request that includes default', async () => {
    mockListModels.mockResolvedValue(makePage([makeModel('a', 'ws1')], 1, 3, 3));

    const { result } = renderHook(
      () => useBaseModelsCount({ workspace: 'ws1', filter: { fileset: true } }),
      createWrapper()
    );

    await waitFor(() => expect(result.current).toBe(3));
    expect(mockListModels).toHaveBeenCalledTimes(1);
    expect(mockListModels).toHaveBeenCalledWith('ws1', {
      filter: { base_model: false, fileset: true },
      include_workspaces: 'default',
      unique_by: 'name',
      page_size: 1,
    });
  });

  it('does not include default twice when listing default', async () => {
    mockListModels.mockResolvedValue(makePage([makeModel('a', 'default')], 1, 2, 2));

    const { result } = renderHook(
      () => useBaseModelsCount({ workspace: 'default' }),
      createWrapper()
    );

    await waitFor(() => expect(result.current).toBe(2));
    expect(mockListModels).toHaveBeenCalledWith(
      'default',
      expect.not.objectContaining({ include_workspaces: expect.anything() })
    );
  });

  it('stays undefined when the request fails', async () => {
    mockListModels.mockRejectedValue(new Error('forbidden'));
    const { queryClient, wrapper } = createWrapper();

    const { result } = renderHook(() => useBaseModelsCount({ workspace: 'ws1' }), { wrapper });

    await waitFor(() => expect(mockListModels).toHaveBeenCalledTimes(1));
    await waitFor(() => expect(queryClient.isFetching()).toBe(0));
    expect(result.current).toBeUndefined();
  });

  it('fetches nothing while disabled', () => {
    const { result } = renderHook(
      () => useBaseModelsCount({ workspace: 'ws1', enabled: false }),
      createWrapper()
    );

    expect(result.current).toBeUndefined();
    expect(mockListModels).not.toHaveBeenCalled();
  });

  it('recounts when the workspace is invalidated', async () => {
    mockListModels.mockResolvedValue(makePage([makeModel('a', 'ws1')], 1, 3, 3));
    const { queryClient, wrapper } = createWrapper();

    const { result } = renderHook(() => useBaseModelsCount({ workspace: 'ws1' }), { wrapper });
    await waitFor(() => expect(result.current).toBe(3));

    mockListModels.mockResolvedValue(makePage([makeModel('a', 'ws1')], 1, 4, 4));
    await act(() =>
      queryClient.invalidateQueries({ queryKey: getBaseModelsQueryKeyPrefix('ws1') })
    );

    await waitFor(() => expect(result.current).toBe(4));
  });
});

describe('getBaseModelsChangedQueryKey', () => {
  const renderListAndCount = (workspace: string, queryClient: QueryClient) => {
    const wrapper = ({ children }: { children: ReactNode }) => (
      <QueryClientProvider client={queryClient}>{children}</QueryClientProvider>
    );
    renderHook(() => useBaseModels({ workspace }), { wrapper });
    renderHook(() => useBaseModelsCount({ workspace }), { wrapper });
  };

  it('refreshes every workspace after a change in default', async () => {
    mockListModels.mockResolvedValue(makePage([makeModel('a', 'default')], 1, 1, 1));
    const { queryClient } = createWrapper();
    renderListAndCount('ws1', queryClient);
    await waitFor(() => expect(mockListModels).toHaveBeenCalledTimes(2));

    await act(() =>
      queryClient.invalidateQueries({ queryKey: getBaseModelsChangedQueryKey('default') })
    );

    await waitFor(() => expect(mockListModels).toHaveBeenCalledTimes(4));
  });

  it('leaves other workspaces alone after a change elsewhere', async () => {
    mockListModels.mockResolvedValue(makePage([makeModel('a', 'ws1')], 1, 1, 1));
    const { queryClient } = createWrapper();
    renderListAndCount('ws1', queryClient);
    await waitFor(() => expect(mockListModels).toHaveBeenCalledTimes(2));

    await act(() =>
      queryClient.invalidateQueries({ queryKey: getBaseModelsChangedQueryKey('ws2') })
    );

    expect(mockListModels).toHaveBeenCalledTimes(2);
  });
});
