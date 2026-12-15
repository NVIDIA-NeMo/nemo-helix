// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import {
  checkPlatformHealth,
  PLATFORM_HEALTH_QUERY_KEY,
  PLATFORM_HEALTH_RETRY_INTERVAL_MS,
} from '@studio/api/platformHealth';
import {
  onlineManager,
  useQueryClient,
  type MutationCacheNotifyEvent,
  type QueryCacheNotifyEvent,
} from '@tanstack/react-query';
import axios from 'axios';
import { useCallback, useEffect, useRef, useState, useSyncExternalStore } from 'react';

export type ConnectionStatus = 'online' | 'offline' | 'unreachable';

// Separate from ['platform-health']: PlatformGuard reads that key and would block the app.
const PROBE_KEY = ['connection-probe'] as const;

const isNetworkError = (error: unknown): boolean =>
  axios.isAxiosError(error) && !error.response && error.code !== 'ERR_CANCELED';

const subscribeOnline = onlineManager.subscribe;
const getOnline = () => onlineManager.isOnline();

export const useConnectionStatus = (): ConnectionStatus => {
  const queryClient = useQueryClient();
  const offline = !useSyncExternalStore(subscribeOnline, getOnline);
  // State rather than observing the probe query: TanStack defers observer notifications on a timer.
  const [unreachable, setUnreachable] = useState(false);
  const wasUnreachable = useRef(false);

  const probe = useCallback(async () => {
    // networkMode 'always': the probe must run even when TanStack thinks we're offline.
    const result = await queryClient
      .fetchQuery({
        queryKey: PROBE_KEY,
        queryFn: checkPlatformHealth,
        staleTime: 0,
        retry: false,
        networkMode: 'always',
      })
      .catch(() => undefined);
    if (!result) {
      return;
    }
    const nowUnreachable = result === 'unreachable';
    const recovered = wasUnreachable.current && !nowUnreachable;
    wasUnreachable.current = nowUnreachable;
    setUnreachable(nowUnreachable);
    if (recovered) {
      void queryClient.invalidateQueries({
        predicate: ({ queryKey: [root] }) =>
          // PlatformGuard keeps platform-health active; an unreachable refetch would block the app.
          root !== PROBE_KEY[0] && root !== PLATFORM_HEALTH_QUERY_KEY[0],
      });
    }
  }, [queryClient]);

  useEffect(() => {
    const onEvent = (event: QueryCacheNotifyEvent | MutationCacheNotifyEvent) => {
      // Only failure actions: fetch/invalidate updates also carry the previous error state.
      if (
        event.type === 'updated' &&
        (event.action.type === 'failed' || event.action.type === 'error') &&
        isNetworkError(event.action.error)
      ) {
        void probe();
      }
    };
    const unsubQueries = queryClient.getQueryCache().subscribe(onEvent);
    const unsubMutations = queryClient.getMutationCache().subscribe(onEvent);
    return () => {
      unsubQueries();
      unsubMutations();
    };
  }, [queryClient, probe]);

  const wasOffline = useRef(offline);
  useEffect(() => {
    if (wasOffline.current && !offline && wasUnreachable.current) {
      void probe();
    }
    wasOffline.current = offline;
  }, [offline, probe]);

  useEffect(() => {
    if (!unreachable) {
      return;
    }
    const id = setInterval(() => void probe(), PLATFORM_HEALTH_RETRY_INTERVAL_MS);
    return () => clearInterval(id);
  }, [unreachable, probe]);

  return offline ? 'offline' : unreachable ? 'unreachable' : 'online';
};
