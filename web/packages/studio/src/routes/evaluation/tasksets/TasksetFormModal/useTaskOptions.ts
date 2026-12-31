// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { getNextPageParam } from '@nemo/common/src/api/common/utils';
import { withOperators } from '@nemo/common/src/api/filterOperators';
import {
  evalsListTasks,
  getEvalsListTasksQueryKey,
} from '@nemo/sdk/generated/evals/evals-plugin-tasks-routes';
import type { TaskFilter } from '@nemo/sdk/generated/evals/schema';
import { parseTaskRef, taskRef } from '@studio/routes/evaluation/taskHelpers';
import { keepPreviousData, useInfiniteQuery } from '@tanstack/react-query';
import { useState } from 'react';
import { useDebounce } from 'use-debounce';

const PAGE_SIZE = 50;
const SEARCH_DEBOUNCE_MS = 300;

const matchesLike = (term: string, value: string) => {
  const pattern = term
    .trim()
    .replace(/[.*+?^${}()|[\]\\]/g, '\\$&')
    .replace(/_/g, '.')
    .replace(/%+/g, '.*');
  return new RegExp(pattern, 'i').test(value);
};

interface Options {
  workspace: string;
  members: string[];
  selected: string[];
  enabled: boolean;
}

export const useTaskOptions = ({ workspace, members, selected, enabled }: Options) => {
  const [search, setSearch] = useState('');
  const term = search.trim();
  const [query] = useDebounce(term, SEARCH_DEBOUNCE_MS);
  const params = {
    page_size: PAGE_SIZE,
    sort: 'name' as const,
    ...(query && { filter: withOperators<TaskFilter>({ name: { $like: query } }) }),
  };

  const {
    data,
    error,
    fetchNextPage,
    hasNextPage,
    isFetchNextPageError,
    isFetchingNextPage,
    isPending,
    isPlaceholderData,
    refetch,
  } = useInfiniteQuery({
    queryKey: [...getEvalsListTasksQueryKey(workspace, params), 'infinite'],
    queryFn: ({ pageParam, signal }) =>
      evalsListTasks(workspace, { ...params, page: pageParam }, signal),
    initialPageParam: 1,
    getNextPageParam,
    placeholderData: keepPreviousData,
    enabled,
  });

  const refKey = (ref: string) => taskRef(parseTaskRef(ref, workspace));
  const memberKeys = new Set(members.map(refKey));
  const names = (data?.pages ?? [])
    .flatMap((page) => page.data)
    .filter((task) => !memberKeys.has(taskRef(task)))
    .map(({ name }) => name);
  const listed = new Set([...members, ...names]);

  const items = [...members, ...selected.filter((ref) => !listed.has(ref)), ...names].map(
    (ref) => ({ value: ref, children: parseTaskRef(ref, workspace).name })
  );

  const loading = isPending || isPlaceholderData || isFetchingNextPage || term !== query;

  const loadMore = async () => {
    if (loading || !hasNextPage) {
      return;
    }
    let result = await fetchNextPage();
    while (
      !result.isError &&
      result.hasNextPage &&
      result.data?.pages.at(-1)?.data.every((task) => memberKeys.has(taskRef(task)))
    ) {
      result = await fetchNextPage();
    }
  };

  return {
    items,
    search,
    setSearch,
    loading,
    error,
    filterMatchFn: matchesLike,
    loadMore,
    retry: () => (isFetchNextPageError ? fetchNextPage() : refetch()),
  };
};
