// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { isValidElement } from 'react';
import { matchRoutes, type RouteObject } from 'react-router';

/** A route page that can load its code ahead of a visit, such as Studio's `lazyRoute` pages. */
interface PreloadablePage {
  preload: () => Promise<void>;
}

const isPreloadablePage = (type: unknown): type is PreloadablePage =>
  (typeof type === 'function' || (typeof type === 'object' && type !== null)) &&
  typeof (type as Partial<PreloadablePage>).preload === 'function';

let routeTree: RouteObject[] = [];

/**
 * Gives `prefetchRoute` the app's route tree. Studio calls this once, before it creates its router.
 * The tree is handed in rather than imported because it imports every page, so importing it here
 * would create a cycle.
 */
export const registerPrefetchRoutes = (routes: RouteObject[]) => {
  routeTree = routes;
};

/**
 * Starts loading the code of every page the router would render at `pathname`, layouts included.
 * A page that's already loaded, a page without `preload`, and a path no route matches cost nothing,
 * so callers can fire this on every hover.
 */
export const prefetchRoute = (pathname: string) => {
  for (const { route } of matchRoutes(routeTree, pathname) ?? []) {
    if (isValidElement(route.element) && isPreloadablePage(route.element.type)) {
      void route.element.type.preload();
    }
  }
};
