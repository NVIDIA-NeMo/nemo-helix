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

/** A lazily loaded page whose code can be fetched before the router renders it. */
export type PreloadableLazy<T extends LazyPage> = FC<ComponentProps<T>> & {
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
 * A route's page, loaded on first render like `React.lazy`, plus `preload()`. The router's render
 * and every preload share one in-flight import, so a prefetch warms exactly the module the router
 * will render. A preload that fails is forgotten, so the next preload, or the router's first
 * render of the page, tries again. A render that already joined the failed import can't retry:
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

  const loadOnce = (): Promise<PageModule<T>> => {
    pending ??= load().then(
      (module) => {
        loaded = module.default as ComponentType<Props>;
        return module;
      },
      (error: unknown) => {
        pending = undefined;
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

  const preload = (): Promise<void> =>
    loadOnce().then(
      () => undefined,
      (error: unknown) => {
        logger.debug('[routes] Prefetching page code failed; the next visit retries it.', error);
      }
    );

  return Object.assign(Page, { preload });
};
