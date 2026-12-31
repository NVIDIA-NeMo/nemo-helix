// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import {
  type MutationKey,
  type QueryClient,
  type QueryKey,
  useMutationState,
} from '@tanstack/react-query';

/** The exact key must identify mutations with a single variables type. */
export function usePendingVariables<TVariables>(mutationKey: MutationKey): TVariables[] {
  return useMutationState({
    filters: { mutationKey, exact: true, status: 'pending' },
    select: ({ state }) => state.variables as TVariables,
  });
}

export function dropFromCachedPages<TRow>(
  client: QueryClient,
  queryKey: QueryKey,
  matches: (row: TRow) => boolean
): void {
  client.setQueriesData<{ data: TRow[] }>({ queryKey }, (page) =>
    Array.isArray(page?.data) && page.data.some(matches)
      ? { ...page, data: page.data.filter((row) => !matches(row)) }
      : page
  );
}
