// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { logger } from '@nemo/common/src/utils/logger';
import { lazy, type LazyExoticComponent } from 'react';

// Whatever component `React.lazy` itself accepts, taken from its signature so it stays in step.
type LazyPage = Parameters<typeof lazy>[0] extends () => Promise<{ default: infer C }> ? C : never;

interface PageModule<T> {
  default: T;
}

/** A `React.lazy` page whose code can be fetched before the router renders it. */
export type PreloadableLazy<T extends LazyPage> = LazyExoticComponent<T> & {
  /**
   * Starts loading the page's code, or joins the load already under way. Resolves once the code
   * is in. Never rejects, so callers can fire and forget.
   */
  preload: () => Promise<void>;
};

// Loads started by the router rendering a page, as opposed to prefetches.
const renderLoads = new Set<Promise<unknown>>();

/** Resolves once no page the router is rendering is still waiting for its code. */
export const waitForRouteLoads = async (): Promise<void> => {
  while (renderLoads.size > 0) {
    await Promise.allSettled(renderLoads);
  }
};

/**
 * `React.lazy` for a route's page, plus `preload()`. The router's render and every preload share
 * one in-flight import, so a prefetch warms exactly the module the router will render. A failed
 * import is forgotten, so the next attempt (another hover, or the router's own render) retries it.
 */
export const lazyRoute = <T extends LazyPage>(
  load: () => Promise<PageModule<T>>
): PreloadableLazy<T> => {
  let pending: Promise<PageModule<T>> | undefined;

  const loadOnce = (): Promise<PageModule<T>> => {
    pending ??= load().catch((error: unknown) => {
      pending = undefined;
      throw error;
    });
    return pending;
  };

  const component = lazy(() => {
    const promise = loadOnce();
    renderLoads.add(promise);
    const untrack = () => {
      renderLoads.delete(promise);
    };
    promise.then(untrack, untrack);
    return promise;
  });

  const preload = (): Promise<void> =>
    loadOnce().then(
      () => undefined,
      (error: unknown) => {
        logger.debug('[routes] Prefetching page code failed; the next visit retries it.', error);
      }
    );

  return Object.assign(component, { preload });
};
