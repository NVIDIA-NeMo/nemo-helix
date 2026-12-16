// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import {
  getBaseModelsQueryKeyPrefix,
  useBaseModelsCount,
} from '@nemo/common/src/api/entity-store/useBaseModels';
import { modelsListModels } from '@nemo/sdk/generated/platform/models';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { act, renderHook, waitFor } from '@testing-library/react';
import type { ReactNode } from 'react';

vi.mock('@nemo/sdk/generated/platform/models', () => ({
  modelsListModels: vi.fn(),
}));

const page = (totalResults: number) =>
  ({
    data: [],
    pagination: {
      page: 1,
      page_size: 1,
      current_page_size: 0,
      total_pages: totalResults,
      total_results: totalResults,
    },
  }) as Awaited<ReturnType<typeof modelsListModels>>;

const mockTotals = (totals: Record<string, number>) => {
  vi.mocked(modelsListModels).mockImplementation(async (workspace) => {
    if (!(workspace in totals)) {
      throw new Error(`no models in ${workspace}`);
    }
    return page(totals[workspace]);
  });
};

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
    mockTotals({ ws1: 3, default: 40 });

    const { result } = renderHook(
      () => useBaseModelsCount({ workspace: 'ws1', filter: { fileset: true } }),
      createWrapper()
    );

    await waitFor(() => expect(result.current).toBe(43));
    for (const workspace of ['ws1', 'default']) {
      expect(modelsListModels).toHaveBeenCalledWith(workspace, {
        filter: { base_model: false, fileset: true },
        page_size: 1,
      });
    }
  });

  it('asks only the default workspace when it is the current workspace', async () => {
    mockTotals({ default: 40 });

    const { result } = renderHook(
      () => useBaseModelsCount({ workspace: 'default' }),
      createWrapper()
    );

    await waitFor(() => expect(result.current).toBe(40));
    expect(modelsListModels).toHaveBeenCalledTimes(1);
  });

  it('stays undefined when one workspace fails', async () => {
    mockTotals({ ws1: 3 });

    const { queryClient, wrapper } = createWrapper();

    const { result } = renderHook(() => useBaseModelsCount({ workspace: 'ws1' }), { wrapper });

    await waitFor(() => expect(modelsListModels).toHaveBeenCalledTimes(2));
    await waitFor(() => expect(queryClient.isFetching()).toBe(0));
    expect(result.current).toBeUndefined();
  });

  it('fetches nothing while disabled', () => {
    mockTotals({ ws1: 3, default: 40 });

    const { result } = renderHook(
      () => useBaseModelsCount({ workspace: 'ws1', enabled: false }),
      createWrapper()
    );

    expect(result.current).toBeUndefined();
    expect(modelsListModels).not.toHaveBeenCalled();
  });

  it('refetches a workspace count when that workspace is invalidated', async () => {
    mockTotals({ ws1: 3, default: 40 });
    const { queryClient, wrapper } = createWrapper();

    const { result } = renderHook(() => useBaseModelsCount({ workspace: 'ws1' }), { wrapper });
    await waitFor(() => expect(result.current).toBe(43));

    mockTotals({ ws1: 3, default: 39 });
    await act(() =>
      queryClient.invalidateQueries({ queryKey: getBaseModelsQueryKeyPrefix('default') })
    );

    await waitFor(() => expect(result.current).toBe(42));
    expect(modelsListModels).toHaveBeenCalledTimes(3);
  });
});
