// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { logger } from '@nemo/common/src/utils/logger';
import {
  type ComponentProps,
  type ComponentType,
  createElement,
  type FC,
  lazy,
  useState,
} from 'react';

// Whatever component `React.lazy` itself accepts, taken from its signature so it stays in step.
type LazyPage = Parameters<typeof lazy>[0] extends () => Promise<{ default: infer C }> ? C : never;

interface PageModule<T> {
  default: T;
}

/** Wait before a preload retries a page whose code failed to load. Doubles per failure, capped. */
export const PRELOAD_RETRY_BASE_MS = 5_000;
export const PRELOAD_RETRY_MAX_MS = 5 * 60_000;

/**
 * How long preloads skip a page after `failures` consecutive failed imports: 5 s, 10 s, 20 s, 40 s,
 * and so on up to 5 min. Hovering across the sidebar would otherwise request a missing file on
 * every pass. Rendering the page never waits: a click always starts a new import, though the
 * browser may answer it with the failure it remembers for that file (see `lazyRoute`).
 */
export const preloadRetryDelay = (failures: number): number =>
  Math.min(PRELOAD_RETRY_BASE_MS * 2 ** (failures - 1), PRELOAD_RETRY_MAX_MS);

/** A lazily loaded page whose code can be fetched before the router renders it. */
export type PreloadableLazy<T extends LazyPage> = FC<ComponentProps<T>> & {
  /**
   * Starts loading the page's code, or joins the load already under way. Resolves once the code
   * is in, or at once while a recent failure holds preloads back (see `preloadRetryDelay`). Never
   * rejects, so callers can fire and forget.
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
 * A route's page, loaded on first render like `React.lazy`, plus `preload()`. The router's render
 * and every preload share one in-flight import, so a prefetch warms exactly the module the router
 * will render. A failed import is forgotten, so the router's first render of the page starts a new
 * one, and so does a preload once its backoff (`preloadRetryDelay`) has passed. A new import is not
 * always a new download: Chromium remembers a module file that failed to load for the life of the
 * tab, so a file that was briefly unreachable can keep failing until the tab reloads. The route's
 * error then asks the user to refresh. A render that already joined the failed import can't retry:
 * `React.lazy` keeps a rejected import for good, so the page shows the route's error on that visit
 * and on later ones, until a preload succeeds or the tab reloads.
 *
 * Once the code is in, the page renders directly instead of through `React.lazy`. `React.lazy`
 * only learns that its import resolved by suspending on its first render, even when the import
 * finished long before. The router's Suspense boundary is new for each route, so it has nothing to
 * keep on screen and shows the page-wide loading state. Without this, a prefetch would save the
 * download but still flash that state on the first visit to the page; only later visits would
 * render straight away.
 */
export const lazyRoute = <T extends LazyPage>(
  load: () => Promise<PageModule<T>>
): PreloadableLazy<T> => {
  type Props = ComponentProps<T>;

  let pending: Promise<PageModule<T>> | undefined;
  let loaded: ComponentType<Props> | undefined;
  // Consecutive failed imports of this page, by render or preload, and the earliest time a
  // preload may try again. Per tab: a reload starts clean.
  let failures = 0;
  let retryPreloadAt = 0;

  const loadOnce = (): Promise<PageModule<T>> => {
    pending ??= load().then(
      (module) => {
        loaded = module.default as ComponentType<Props>;
        failures = 0;
        return module;
      },
      (error: unknown) => {
        pending = undefined;
        failures += 1;
        retryPreloadAt = Date.now() + preloadRetryDelay(failures);
        throw error;
      }
    );
    return pending;
  };

  const LazyComponent = lazy(() => {
    const promise = loadOnce();
    renderLoads.add(promise);
    const untrack = () => {
      renderLoads.delete(promise);
    };
    promise.then(untrack, untrack);
    return promise;
  }) as unknown as ComponentType<Props>;

  const Page: FC<Props> = (props) => {
    // Chosen once per mount: swapping `LazyComponent` for the loaded page in place remounts it.
    const [Component] = useState(() => loaded ?? LazyComponent);
    return createElement(Component, props);
  };

  const preload = (): Promise<void> => {
    // Only preloads back off. The router's render calls `loadOnce` through `React.lazy`, so
    // opening the page always tries again.
    if (!pending && Date.now() < retryPreloadAt) {
      return Promise.resolve();
    }
    return loadOnce().then(
      () => undefined,
      (error: unknown) => {
        logger.debug(
          `[routes] Prefetching page code failed ${failures} time(s); preloads skip it for ${preloadRetryDelay(failures) / 1000} s.`,
          error
        );
      }
    );
  };

  return Object.assign(Page, { preload });
};
