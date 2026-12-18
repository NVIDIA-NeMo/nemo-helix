// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import type { WithFilterOperators } from '@nemo/common/src/api/filterOperators';
import { DEFAULT_NAMESPACE } from '@nemo/common/src/constants';
import { DEFAULT_PAGE_SIZE, QUERY_PREFIX_ENTITY_STORE } from '@nemo/common/src/constants/api';
import { isBaseModel } from '@nemo/common/src/utils/models';
import { modelsListModels } from '@nemo/sdk/generated/platform/models';
import type {
  ModelEntity,
  ModelEntityFilter,
  ModelEntitysPage,
  ModelsListModelsParams,
} from '@nemo/sdk/generated/platform/schema';
import { ModelEntitySortField } from '@nemo/sdk/generated/platform/schema/ModelEntitySortField';
import { useInfiniteQuery, useQuery } from '@tanstack/react-query';
import { useCallback, useMemo } from 'react';

/**
 * Widened input type for `useBaseModels({ filter })`. The generated SDK models
 * filter fields as bare scalars, but the NeMo Helix API accepts operator
 * objects on every field via the same unified filter syntax (`$like`, `$gte`,
 * etc). Coercion back to `ModelEntityFilter` happens once at the SDK boundary
 * below.
 */
export type ModelEntityFilterInput = WithFilterOperators<ModelEntityFilter>;

export interface UseBaseModelsOptions {
  workspace: string;
  filter?: ModelEntityFilterInput;
  sort?: ModelEntitySortField;
  enabled?: boolean;
}

export interface UseBaseModelsResult {
  models: ModelEntity[];
  isLoading: boolean;
  isError: boolean;
  error: Error | null;
  hasNextPage: boolean;
  isFetchingNextPage: boolean;
  isFetchNextPageError: boolean;
  fetchNextPage: () => Promise<void>;
  refetch: () => void;
}

export const getBaseModelsQueryKeyPrefix = (workspace: string) => [
  QUERY_PREFIX_ENTITY_STORE,
  'base-models',
  workspace,
];

export const getBaseModelsChangedQueryKey = (workspace: string) =>
  workspace === DEFAULT_NAMESPACE
    ? [QUERY_PREFIX_ENTITY_STORE, 'base-models']
    : getBaseModelsQueryKeyPrefix(workspace);

const getBaseModelsQueryKey = (
  workspace: string,
  filter?: ModelEntityFilterInput,
  sort?: ModelEntitySortField
) => [...getBaseModelsQueryKeyPrefix(workspace), 'infinite', filter, sort];

const getBaseModelsCountQueryKey = (workspace: string, filter?: ModelEntityFilterInput) => [
  ...getBaseModelsQueryKeyPrefix(workspace),
  'count',
  filter,
];

const getTotalResults = (page: ModelEntitysPage) =>
  page.pagination?.total_results ?? page.data.length;

const listWithDefaultModels = (workspace: string, params: ModelsListModelsParams) => {
  if (workspace === DEFAULT_NAMESPACE) {
    return modelsListModels(workspace, params);
  }
  return modelsListModels('-', {
    ...params,
    workspaces: `${workspace},${DEFAULT_NAMESPACE}`,
    distinct_on: 'name',
  });
};

const getNextPageParam = (lastPage: ModelEntitysPage) => {
  if (!lastPage.pagination) {
    return undefined;
  }
  const { page, total_pages } = lastPage.pagination;
  return page < total_pages ? page + 1 : undefined;
};

/**
 * Fetches base models from the current workspace together with the default
 * workspace. The API keeps one model per name, with workspace models taking
 * precedence.
 *
 * Pagination is consumer-driven via `fetchNextPage` / `hasNextPage` /
 * `isFetchingNextPage`, following the same pattern as {@link useFilesetsInfinite}.
 *
 * Includes the default workspace because base models typically live there
 * (auto-discovered from providers like nvidia-build), but users may also
 * register providers in their own workspace.
 */
export function useBaseModels({
  workspace,
  filter,
  sort = ModelEntitySortField.name,
  enabled = true,
}: UseBaseModelsOptions): UseBaseModelsResult {
  const query = useInfiniteQuery({
    queryKey: getBaseModelsQueryKey(workspace, filter, sort),
    queryFn: ({ pageParam }) =>
      listWithDefaultModels(workspace, {
        // Cast reflects the SDK's scalar-only modeling of filter fields; see ModelEntityFilterInput.
        filter: { base_model: false, ...filter } as ModelEntityFilter,
        page_size: DEFAULT_PAGE_SIZE,
        sort,
        page: pageParam,
      }),
    getNextPageParam,
    enabled,
    initialPageParam: 1,
  });

  const { hasNextPage, isFetchingNextPage, fetchNextPage: fetchNextQueryPage, refetch } = query;

  const fetchNextPage = useCallback(async () => {
    if (hasNextPage && !isFetchingNextPage) {
      await fetchNextQueryPage();
    }
  }, [hasNextPage, isFetchingNextPage, fetchNextQueryPage]);

  const models = useMemo(
    () => query.data?.pages.flatMap((page) => page.data).filter(isBaseModel) ?? [],
    [query.data]
  );

  return {
    models,
    isLoading: query.isLoading,
    isError: query.isError,
    error: query.error,
    hasNextPage,
    isFetchingNextPage,
    isFetchNextPageError: query.isFetchNextPageError,
    fetchNextPage,
    refetch: () => {
      void refetch();
    },
  };
}

export interface UseBaseModelsCountOptions {
  workspace: string;
  filter?: Omit<ModelEntityFilterInput, 'name'>;
  enabled?: boolean;
}

export function useBaseModelsCount({
  workspace,
  filter,
  enabled = true,
}: UseBaseModelsCountOptions): number | undefined {
  const { data } = useQuery({
    queryKey: getBaseModelsCountQueryKey(workspace, filter),
    queryFn: () =>
      listWithDefaultModels(workspace, {
        filter: { base_model: false, ...filter } as ModelEntityFilter,
        page_size: 1,
      }),
    select: getTotalResults,
    enabled,
  });
  return data;
}
