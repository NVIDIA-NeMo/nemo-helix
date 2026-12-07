// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import {
  getConnectivityStatus,
  installAxiosConnectivityTracking,
  reportServerResponse,
  setReachabilityCheck,
  subscribeConnectivity,
} from '@nemo/sdk/src/utils/connectivity';
import { checkPlatformHealth } from '@studio/api/platformHealth';
import { onlineManager, type QueryClient } from '@tanstack/react-query';
import axios from 'axios';

/** How often Studio re-checks the platform while it is unreachable. */
export const CONNECTIVITY_PROBE_INTERVAL_MS = 5_000;

// A 404 means something answered, so the platform is reachable even without the liveness route.
const isPlatformReachable = async (): Promise<boolean> =>
  (await checkPlatformHealth()) !== 'unreachable';

/**
 * Pauses queries while Studio can't reach the server, and refreshes them once it can again.
 *
 * @returns a function that stops the sync and marks the query layer online again
 */
export const startConnectivitySync = (client: QueryClient): (() => void) => {
  // The generated fetchers install this too. Installing here covers direct axios callers
  // whatever order modules load in. It is a no-op once installed.
  installAxiosConnectivityTracking(axios);
  const clearReachabilityCheck = setReachabilityCheck(isPlatformReachable);

  onlineManager.setEventListener((setOnline) => {
    const sync = (): void => setOnline(getConnectivityStatus() === 'online');
    sync();
    return subscribeConnectivity(sync);
  });

  let previousStatus = getConnectivityStatus();
  let probeTimer: ReturnType<typeof setInterval> | undefined;
  let isProbing = false;

  const probe = async (): Promise<void> => {
    if (isProbing) return;
    isProbing = true;
    try {
      if (await isPlatformReachable()) reportServerResponse();
    } finally {
      isProbing = false;
    }
  };

  const stopProbe = (): void => {
    if (probeTimer === undefined) return;
    clearInterval(probeTimer);
    probeTimer = undefined;
  };

  const handleStatusChange = (): void => {
    const status = getConnectivityStatus();
    if (status === 'unreachable') {
      probeTimer ??= setInterval(() => void probe(), CONNECTIVITY_PROBE_INTERVAL_MS);
    } else {
      stopProbe();
    }
    if (status === 'online' && previousStatus !== 'online') {
      // Refresh whatever went stale while disconnected. Leave refetches already under way alone.
      void client.invalidateQueries(undefined, { cancelRefetch: false });
    }
    previousStatus = status;
  };

  const unsubscribe = subscribeConnectivity(handleStatusChange);

  return () => {
    unsubscribe();
    stopProbe();
    clearReachabilityCheck();
    onlineManager.setEventListener(() => undefined);
    onlineManager.setOnline(true);
  };
};
