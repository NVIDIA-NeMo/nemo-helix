// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import {
  checkPlatformHealth,
  PLATFORM_HEALTH_QUERY_KEY,
  PLATFORM_HEALTH_RETRY_INTERVAL_MS,
  type PlatformHealthStatus,
} from '@studio/api/platformHealth';
import {
  onlineManager,
  useQuery,
  useQueryClient,
  type MutationCacheNotifyEvent,
  type QueryCacheNotifyEvent,
} from '@tanstack/react-query';
import axios from 'axios';
import { useEffect, useSyncExternalStore } from 'react';

export type ConnectionStatus = 'online' | 'offline' | 'unreachable';

// Separate from ['platform-health']: PlatformGuard reads that key and would block the app.
const PROBE_KEY = ['connection-probe'] as const;

// A proxy or load balancer in front of a dead platform answers with these instead of failing
// the connection. Probing is cheap and only flips to unreachable if the liveness check fails too.
const GATEWAY_STATUSES: ReadonlySet<number> = new Set([502, 503, 504]);

const isNetworkError = (error: unknown): boolean =>
  axios.isAxiosError(error) &&
  (error.response ? GATEWAY_STATUSES.has(error.response.status) : error.code !== 'ERR_CANCELED');

const subscribeOnline = onlineManager.subscribe;
const getOnline = () => onlineManager.isOnline();

export const useConnectionStatus = (): ConnectionStatus => {
  const queryClient = useQueryClient();
  const offline = !useSyncExternalStore(subscribeOnline, getOnline);

  // Starts 'live' without fetching. It re-probes on reconnect and polls while unreachable.
  const { data: health } = useQuery({
    queryKey: PROBE_KEY,
    queryFn: checkPlatformHealth,
    initialData: 'live' as PlatformHealthStatus,
    staleTime: Infinity,
    gcTime: Infinity,
    retry: false,
    // The probe must run even when TanStack thinks we're offline.
    networkMode: 'always',
    refetchOnReconnect: (query) => query.state.data === 'unreachable' && 'always',
    refetchOnWindowFocus: false,
    refetchInterval: (query) =>
      query.state.data === 'unreachable' ? PLATFORM_HEALTH_RETRY_INTERVAL_MS : false,
  });

  // The query cache is the external system: other queries' network failures trigger a probe,
  // and a probe that finds the platform back refetches what failed while it was down.
  useEffect(() => {
    // Seeded from the cache: a remount mid-outage must still run the recovery refetch.
    let wasUnreachable = queryClient.getQueryData(PROBE_KEY) === 'unreachable';
    const onEvent = (event: QueryCacheNotifyEvent | MutationCacheNotifyEvent) => {
      if (event.type !== 'updated') {
        return;
      }
      const { action } = event;
      if ('query' in event && event.query.queryKey[0] === PROBE_KEY[0]) {
        if (action.type === 'success') {
          const nowUnreachable = action.data === 'unreachable';
          if (wasUnreachable && !nowUnreachable) {
            void queryClient.invalidateQueries({
              predicate: ({ queryKey: [root] }) =>
                // PlatformGuard keeps platform-health active; an unreachable refetch would block the app.
                root !== PROBE_KEY[0] && root !== PLATFORM_HEALTH_QUERY_KEY[0],
            });
          }
          wasUnreachable = nowUnreachable;
        }
        return;
      }
      // Only failure actions: fetch/invalidate updates also carry the previous error state.
      if ((action.type === 'failed' || action.type === 'error') && isNetworkError(action.error)) {
        void queryClient.refetchQueries({ queryKey: PROBE_KEY }, { cancelRefetch: false });
      }
    };
    const unsubQueries = queryClient.getQueryCache().subscribe(onEvent);
    const unsubMutations = queryClient.getMutationCache().subscribe(onEvent);
    return () => {
      unsubQueries();
      unsubMutations();
    };
  }, [queryClient]);

  return offline ? 'offline' : health === 'unreachable' ? 'unreachable' : 'online';
};
