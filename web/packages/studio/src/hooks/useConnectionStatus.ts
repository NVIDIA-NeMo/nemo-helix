// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { checkPlatformHealth, PLATFORM_HEALTH_RETRY_INTERVAL_MS } from '@studio/api/platformHealth';
import { onlineManager, useQueryClient } from '@tanstack/react-query';
import axios from 'axios';
import { useCallback, useEffect, useRef, useState, useSyncExternalStore } from 'react';

export type ConnectionStatus = 'online' | 'offline' | 'unreachable';

// Separate from ['platform-health']: PlatformGuard reads that key and would block the app.
const PROBE_KEY = ['connection-probe'] as const;

const isNetworkError = (error: unknown): boolean =>
  axios.isAxiosError(error) && !error.response && error.code !== 'ERR_CANCELED';

type Failable = { state: { status: string; error: unknown } };

export const useConnectionStatus = (): ConnectionStatus => {
  const queryClient = useQueryClient();
  const offline = !useSyncExternalStore(onlineManager.subscribe.bind(onlineManager), () =>
    onlineManager.isOnline()
  );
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
      void queryClient.invalidateQueries({ predicate: (q) => q.queryKey[0] !== PROBE_KEY[0] });
    }
  }, [queryClient]);

  useEffect(() => {
    const onEvent = (event: { type: string; query?: Failable; mutation?: Failable }) => {
      const failed = event.query ?? event.mutation;
      if (
        event.type === 'updated' &&
        failed?.state.status === 'error' &&
        isNetworkError(failed.state.error)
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

  useEffect(() => {
    if (!unreachable) {
      return;
    }
    const id = setInterval(() => void probe(), PLATFORM_HEALTH_RETRY_INTERVAL_MS);
    return () => clearInterval(id);
  }, [unreachable, probe]);

  return offline ? 'offline' : unreachable ? 'unreachable' : 'online';
};
