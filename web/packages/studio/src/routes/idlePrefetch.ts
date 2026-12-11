// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { waitForRouteLoads } from '@studio/routes/lazyRoute';

/** Loads one page's code. Must be idempotent and must not reject. */
export type Prefetch = () => Promise<void>;

/** Stand-in for an idle period where the browser has no `requestIdleCallback` (Safari). */
export const IDLE_FALLBACK_DELAY_MS = 500;

/** The browser signals idle prefetching waits on; injectable for tests. */
export interface IdlePrefetchEnvironment {
  /** Resolves once the document and its scripts have finished loading. */
  whenPageLoaded: () => Promise<void>;
  /** Resolves once no page the router is rendering is still waiting for its code. */
  whenRouteLoadsSettle: () => Promise<void>;
  /** Calls back in the browser's next idle period. Returns a function that cancels the call. */
  onIdle: (callback: () => void) => () => void;
  /** Whether the user has asked the browser to use less data. */
  saveData: () => boolean;
}

interface NetworkInformationLike {
  saveData?: boolean;
}

const whenPageLoaded = (): Promise<void> =>
  document.readyState === 'complete'
    ? Promise.resolve()
    : new Promise((resolve) => {
        window.addEventListener('load', () => resolve(), { once: true });
      });

const onIdle = (callback: () => void): (() => void) => {
  if (typeof requestIdleCallback === 'function') {
    const handle = requestIdleCallback(() => callback());
    return () => cancelIdleCallback(handle);
  }
  const handle = setTimeout(callback, IDLE_FALLBACK_DELAY_MS);
  return () => clearTimeout(handle);
};

// `navigator.connection` (Network Information API) is not in TypeScript's DOM lib.
const saveData = (): boolean =>
  (navigator as Navigator & { connection?: NetworkInformationLike }).connection?.saveData === true;

export const browserIdlePrefetchEnvironment: IdlePrefetchEnvironment = {
  whenPageLoaded,
  whenRouteLoadsSettle: waitForRouteLoads,
  onIdle,
  saveData,
};

/**
 * Loads each page's code in order, one at a time. Nothing starts until the document has loaded,
 * and each page waits for the router to finish loading any page it is rendering and then for an
 * idle period, so prefetching never competes with the page the user is opening. Skipped entirely
 * when the user has asked to save data. Returns a function that stops whatever is left.
 */
export const startIdlePrefetch = (
  prefetches: readonly Prefetch[],
  env: IdlePrefetchEnvironment = browserIdlePrefetchEnvironment
): (() => void) => {
  let cancelled = false;
  let cancelIdle: (() => void) | undefined;

  const idle = () =>
    new Promise<void>((resolve) => {
      cancelIdle = env.onIdle(resolve);
    });

  const run = async () => {
    await env.whenPageLoaded();
    for (const prefetch of prefetches) {
      await env.whenRouteLoadsSettle();
      if (cancelled) {
        return;
      }
      await idle();
      if (cancelled) {
        return;
      }
      await prefetch().catch(() => undefined);
    }
  };

  if (prefetches.length > 0 && !env.saveData()) {
    void run();
  }

  return () => {
    cancelled = true;
    cancelIdle?.();
  };
};
