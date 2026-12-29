// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { useToast } from '@nemo/common/src/providers/toast/useToast';
import {
  getEvaluation,
  getGetEvaluationQueryKey,
  getListEvaluationsQueryKey,
  type ListEvaluationsQueryError,
  patchEvaluation,
  useListEvaluations,
  usePinEvaluation,
  useUnpinEvaluation,
} from '@nemo/sdk/generated/platform/evaluations';
import type {
  EvaluationFilter,
  EvaluationResponse,
  EvaluationResponsesPage,
  ListEvaluationsParams,
} from '@nemo/sdk/generated/platform/schema';
import {
  hashKey,
  keepPreviousData,
  type QueryClient,
  useMutation,
  useMutationState,
  useQueryClient,
} from '@tanstack/react-query';
import { AxiosError } from 'axios';
import { useCallback, useMemo, useRef, useState } from 'react';

/** An API response plus the stable `id` the data view needs. */
export type EvaluationRow = EvaluationResponse & { id: string };
export type ListEvaluationsSortParam = NonNullable<ListEvaluationsParams['sort']>;

export const LAST_EXPERIMENT_REASON = 'This evaluation must belong to at least one experiment.';
export const canRemoveFromGroup = (row: EvaluationRow) => (row.experiment_ids ?? []).length > 1;

const toRows = (experiments: EvaluationResponse[] | undefined): EvaluationRow[] =>
  (experiments ?? []).map((experiment) => ({
    ...experiment,
    id: experiment.id ?? experiment.name ?? '',
  }));

/**
 * Pinned rows are shown in full atop every page rather than paginated, so the whole pin set is
 * fetched in one request. A group's pin set is a small curated list; this bound keeps that request
 * well under the API's max page size (1000) while covering any realistic number of pins.
 */
const MAX_PINNED_ROWS = 100;

const REMOVAL_MUTATION_KEY = 'remove-evaluation-from-experiment';

const membershipWrites = new WeakMap<QueryClient, Set<string>>();

/** Serialize membership replacements in this client, including any read and reconciliation. */
export const evaluationMembershipWrites = {
  acquire(client: QueryClient, workspace: string, name: string) {
    const key = hashKey([workspace, name]);
    let pending = membershipWrites.get(client);
    if (!pending) {
      pending = new Set();
      membershipWrites.set(client, pending);
    }
    if (pending.has(key)) {
      return false;
    }
    pending.add(key);
    return true;
  },
  release(client: QueryClient, workspace: string, name: string) {
    membershipWrites.get(client)?.delete(hashKey([workspace, name]));
  },
};

const removalName = (variables: unknown) =>
  variables &&
  typeof variables === 'object' &&
  'name' in variables &&
  typeof variables.name === 'string'
    ? variables.name
    : undefined;

interface OptimisticPin {
  readonly row: EvaluationRow;
  readonly pinnedScope: string;
  readonly unpinnedPage: string;
}

export interface UseExperimentEvaluationsParams {
  workspace: string;
  experimentId: string;
  filter: Partial<EvaluationFilter> | undefined;
  search: string;
  page: number;
  pageSize: number;
  /** Omit (undefined) when no column sort is active; the API then defaults to -created_at. */
  sort?: ListEvaluationsSortParam;
}

export interface ExperimentEvaluations {
  /** Pinned rows first (newest-pinned first), then the current page of unpinned rows. */
  rows: EvaluationRow[];
  /** Pins the row if unpinned, unpins it otherwise, then refetches both lists. */
  togglePin: (row: EvaluationRow) => void;
  /** Hides the evaluation immediately while removing its membership in the current group.
   * No-ops when this is its only group — every evaluation must belong to at least one. */
  removeFromGroup: (row: EvaluationRow) => void;
  /**
   * Row count that drives pagination: the unpinned total. Pinned rows ride atop every page and are
   * not paginated, so they're excluded; falls back to the pinned count when nothing is unpinned so
   * a fully-pinned group still renders one page instead of reading as empty.
   */
  totalCount: number;
  error: ListEvaluationsQueryError | null;
  /** True until both queries have loaded once; ignores background refetches (page changes, pins). */
  isLoading: boolean;
  /** True when either query is fetching */
  isFetching: boolean;
  /**
   * True once the sortable (unpinned) page has loaded successfully for the current sort. Tracks the
   * current sort key specifically — it stays false while a new sort is in flight or has errored — so
   * callers can record the last good sort for sort-error recovery.
   */
  isSuccess: boolean;
}

/**
 * Loads one experiment group's experiments as two queries — the full pinned set (`is_pinned=true`,
 * sorted `-pinned_at`) and the current page of unpinned (`is_pinned=false`) — and concatenates them
 * so pinned rows top every page. Pagination covers only the unpinned set; the pinned set is fetched
 * once and repeated atop every page rather than paginated. A pin/unpin moves the visible row
 * immediately and reconciles both lists with the API result.
 */
export function useExperimentEvaluations({
  workspace,
  experimentId,
  filter,
  search,
  page,
  pageSize,
  sort,
}: UseExperimentEvaluationsParams): ExperimentEvaluations {
  const queryClient = useQueryClient();
  const toast = useToast();
  const isRemoving = useCallback(
    (name: string) =>
      queryClient.isMutating({
        mutationKey: [REMOVAL_MUTATION_KEY, workspace],
        exact: true,
        predicate: (mutation) => removalName(mutation.state.variables) === name,
      }) > 0,
    [queryClient, workspace]
  );

  const baseFilter = {
    ...filter,
    ...(search && { name: { $like: search } }),
    // Spread last so the group scope can't be overridden by a user filter.
    experiment_id: experimentId,
  };
  const pinnedScope = hashKey([workspace, baseFilter]);
  const unpinnedPage = hashKey([page, pageSize, sort]);
  const listQueryOptions = {
    query: {
      placeholderData: keepPreviousData,
      enabled: !!experimentId,
    },
  };

  const {
    data: pinnedResponse,
    isLoading: isPinnedLoading,
    isFetching: isPinnedFetching,
    isPlaceholderData: isPinnedPlaceholder,
    error: pinnedError,
  } = useListEvaluations(
    workspace,
    {
      page: 1,
      page_size: MAX_PINNED_ROWS,
      sort: '-pinned_at',
      filter: { ...baseFilter, is_pinned: true } as EvaluationFilter,
    },
    listQueryOptions
  );

  const {
    data: unpinnedResponse,
    isLoading: isUnpinnedLoading,
    isFetching: isUnpinnedFetching,
    isSuccess: isUnpinnedSuccess,
    isPlaceholderData: isUnpinnedPlaceholder,
    error: unpinnedError,
  } = useListEvaluations(
    workspace,
    {
      page,
      page_size: pageSize,
      sort,
      filter: { ...baseFilter, is_pinned: false } as EvaluationFilter,
    },
    listQueryOptions
  );

  const pinned = useMemo(() => toRows(pinnedResponse?.data), [pinnedResponse]);
  const unpinned = useMemo(() => toRows(unpinnedResponse?.data), [unpinnedResponse]);

  // Pin actions are guarded locally; removals share a guard across all boards in the workspace.
  const pendingRef = useRef<Set<string>>(new Set());
  const [optimisticPins, setOptimisticPins] = useState(() => new Map<string, OptimisticPin>());
  const clearOptimisticPin = useCallback((name: string) => {
    setOptimisticPins((current) => {
      if (!current.has(name)) {
        return current;
      }
      const next = new Map(current);
      next.delete(name);
      return next;
    });
  }, []);

  // Scope invalidation to this group's experiment lists (any page/sort/filter, pinned and unpinned)
  // via a partial key match on experiment_id, so a pin/unpin doesn't refetch other groups'
  // lists. Returned (not voided) so the mutation's onSuccess awaits the refetch before onSettled
  // re-enables the row.
  const invalidateList = useCallback(
    () =>
      queryClient.invalidateQueries({
        queryKey: getListEvaluationsQueryKey(workspace, {
          filter: { experiment_id: experimentId },
        }),
      }),
    [queryClient, workspace, experimentId]
  );

  const finishPin = (name: string) => {
    clearOptimisticPin(name);
    pendingRef.current.delete(name);
  };
  const failPin = (name: string, message: string) => {
    clearOptimisticPin(name);
    toast.error(message);
    return invalidateList();
  };

  const { mutate: pinEvaluation } = usePinEvaluation({
    mutation: {
      onSuccess: invalidateList,
      onError: (_error, { name }) => failPin(name, 'Failed to pin evaluation.'),
      onSettled: (_data, _error, { name }) => finishPin(name),
    },
  });
  const { mutate: unpinEvaluation } = useUnpinEvaluation({
    mutation: {
      onSuccess: invalidateList,
      onError: (_error, { name }) => failPin(name, 'Failed to unpin evaluation.'),
      onSettled: (_data, _error, { name }) => finishPin(name),
    },
  });

  const togglePin = useCallback(
    (row: EvaluationRow) => {
      const { name } = row;
      if (pendingRef.current.has(name) || isRemoving(name)) {
        return;
      }
      pendingRef.current.add(name);
      const wasPinned = row.pinned_at != null;
      const source = wasPinned ? pinned : unpinned;
      const sourceIsPlaceholder = wasPinned ? isPinnedPlaceholder : isUnpinnedPlaceholder;
      const sourceRow = sourceIsPlaceholder
        ? undefined
        : source.find((candidate) => candidate.name === name);
      if (sourceRow) {
        const optimisticRow = {
          ...sourceRow,
          pinned_at: wasPinned ? null : new Date().toISOString(),
        };
        setOptimisticPins((current) =>
          new Map(current).set(name, { row: optimisticRow, pinnedScope, unpinnedPage })
        );
      }
      if (wasPinned) {
        unpinEvaluation({ workspace, name });
      } else {
        pinEvaluation({ workspace, name });
      }
    },
    [
      isPinnedPlaceholder,
      isRemoving,
      isUnpinnedPlaceholder,
      pinEvaluation,
      pinned,
      pinnedScope,
      unpinEvaluation,
      unpinned,
      unpinnedPage,
      workspace,
    ]
  );

  const pendingRemovals = useMutationState({
    filters: {
      mutationKey: [REMOVAL_MUTATION_KEY],
      status: 'pending',
    },
    select: (mutation) => ({
      workspace: mutation.options.mutationKey?.[1],
      sourceExperimentId: mutation.state.context,
      name: removalName(mutation.state.variables),
    }),
  });
  const { mutate: removeMembership } = useMutation({
    mutationKey: [REMOVAL_MUTATION_KEY, workspace],
    mutationFn: async ({
      workspace,
      name,
      sourceExperimentId,
    }: {
      workspace: string;
      name: string;
      sourceExperimentId: string;
    }) => {
      const evaluation = await getEvaluation(workspace, name);
      if (!evaluation.experiment_ids.includes(sourceExperimentId)) {
        return evaluation;
      }
      const experiment_ids = evaluation.experiment_ids.filter((id) => id !== sourceExperimentId);
      if (!experiment_ids.length) {
        throw new Error(LAST_EXPERIMENT_REASON);
      }
      return patchEvaluation(workspace, name, { experiment_ids });
    },
    onMutate: ({ sourceExperimentId }) => sourceExperimentId,
    onSuccess: ({ experiment_ids }, { workspace, name, sourceExperimentId }) => {
      toast.success('Removed the evaluation from this experiment.');
      const remainingLists = experiment_ids.map((experiment_id) => ({
        queryKey: getListEvaluationsQueryKey(workspace, { filter: { experiment_id } }),
      }));
      // Apply just the removal: another board may already have fetched newer memberships.
      for (const list of remainingLists) {
        queryClient.setQueriesData<EvaluationResponsesPage>(list, (page) => {
          const index = page?.data.findIndex((row) => row.name === name) ?? -1;
          if (!page || index < 0) {
            return page;
          }
          const row = page.data[index];
          if (!row.experiment_ids.includes(sourceExperimentId)) {
            return page;
          }
          return {
            ...page,
            data: page.data.toSpliced(index, 1, {
              ...row,
              experiment_ids: row.experiment_ids.filter((id) => id !== sourceExperimentId),
            }),
          };
        });
      }
      return Promise.all([
        queryClient.invalidateQueries({
          queryKey: getListEvaluationsQueryKey(workspace, {
            filter: { experiment_id: sourceExperimentId },
          }),
        }),
        ...remainingLists.map((list) => queryClient.invalidateQueries(list)),
        queryClient.invalidateQueries({
          queryKey: getGetEvaluationQueryKey(workspace, name),
          exact: true,
        }),
      ]);
    },
    onError: (error) => {
      const detail: unknown =
        error instanceof AxiosError ? error.response?.data?.detail : error.message;
      const message = 'Failed to remove the evaluation from this experiment.';
      toast.error(typeof detail === 'string' && detail ? `${message} ${detail}` : message);
    },
    onSettled: (_data, _error, { workspace, name }) => {
      evaluationMembershipWrites.release(queryClient, workspace, name);
    },
  });

  const removeFromGroup = useCallback(
    (row: EvaluationRow) => {
      const { name } = row;
      // The API rejects an empty `experiment_ids`, so block removing an evaluation's only group.
      if (
        pendingRef.current.has(name) ||
        !canRemoveFromGroup(row) ||
        !evaluationMembershipWrites.acquire(queryClient, workspace, name)
      ) {
        return;
      }
      removeMembership({ workspace, name, sourceExperimentId: experimentId });
    },
    [workspace, experimentId, removeMembership, queryClient]
  );

  const rows = useMemo<EvaluationRow[]>(() => {
    const displayedPinned = optimisticPins.size
      ? pinned.filter((row) => {
          const move = optimisticPins.get(row.name);
          return !(move?.pinnedScope === pinnedScope && move.row.pinned_at === null);
        })
      : pinned;
    const pinnedNames = new Set(displayedPinned.map((row) => row.name));
    const newestPinned: EvaluationRow[] = [];
    const movedToUnpinned: EvaluationRow[] = [];

    // Keep the moved row until both lists settle, even when the source refetch finishes first.
    // Only the pinned bucket is shared across pages. Never guess an unpinned row's new page.
    for (const move of optimisticPins.values()) {
      if (move.pinnedScope !== pinnedScope) {
        continue;
      }
      if (move.row.pinned_at === null) {
        if (move.unpinnedPage === unpinnedPage) {
          movedToUnpinned.push(move.row);
        }
      } else if (!pinnedNames.has(move.row.name)) {
        newestPinned.push(move.row);
        pinnedNames.add(move.row.name);
      }
    }

    // Prefer refetched destination rows and never render a name in both buckets.
    const displayedUnpinned = unpinned.filter((row) => {
      if (pinnedNames.has(row.name)) {
        return false;
      }
      const move = isUnpinnedPlaceholder ? optimisticPins.get(row.name) : undefined;
      return !(
        move?.pinnedScope === pinnedScope &&
        move.row.pinned_at === null &&
        move.unpinnedPage !== unpinnedPage
      );
    });
    const unpinnedNames = movedToUnpinned.length
      ? new Set(displayedUnpinned.map((row) => row.name))
      : undefined;
    // The server already orders its pinned bucket. Sort only when adding local pins, preserving
    // the order of ties within each list.
    const orderedPinned = newestPinned.length
      ? [...newestPinned.reverse(), ...displayedPinned].sort(
          (a, b) =>
            (b.pinned_at ? Date.parse(b.pinned_at) : -Infinity) -
            (a.pinned_at ? Date.parse(a.pinned_at) : -Infinity)
        )
      : displayedPinned;
    return [
      ...orderedPinned,
      ...displayedUnpinned,
      ...movedToUnpinned.filter((row) => !unpinnedNames?.has(row.name)),
    ];
  }, [isUnpinnedPlaceholder, optimisticPins, pinned, pinnedScope, unpinned, unpinnedPage]);
  const displayedRows = useMemo(() => {
    const hidden = pendingRemovals.filter(
      (removal) => removal.workspace === workspace && removal.sourceExperimentId === experimentId
    );
    return hidden.length
      ? rows.filter((row) => !hidden.some((removal) => removal.name === row.name))
      : rows;
  }, [experimentId, pendingRemovals, rows, workspace]);

  // Pagination covers the unpinned set only — pinned rows are a fixed header repeated atop every
  // page, so counting them would inflate the page count and add trailing pages that show nothing
  // but the (already-visible) pinned rows. Fall back to the pinned count when nothing is unpinned so
  // a fully-pinned group still renders a single page instead of reading as empty.
  const unpinnedTotal = unpinnedResponse?.pagination?.total_results ?? unpinned.length;
  const totalCount = unpinnedTotal > 0 ? unpinnedTotal : pinned.length;
  const error = pinnedError ?? unpinnedError;
  // react-query's per-query isLoading is true only on first load (keepPreviousData keeps data across
  // refetches, so isPending stays false). OR-ing the two keeps the table in its loading state until
  // both lists have loaded once, rather than clearing as soon as the faster query returns.
  const isLoading = isPinnedLoading || isUnpinnedLoading;
  const isFetching = isPinnedFetching || isUnpinnedFetching;
  // Sort-error recovery keys off the unpinned (sort-carrying) query. Exclude placeholder data so
  // `keepPreviousData`'s in-flight 'success' doesn't bank an about-to-fail sort as the last good one.
  const isSuccess = isUnpinnedSuccess && !isUnpinnedPlaceholder;

  return {
    rows: displayedRows,
    togglePin,
    removeFromGroup,
    totalCount,
    error,
    isLoading,
    isFetching,
    isSuccess,
  };
}
