// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { isValidElement, type ReactElement } from 'react';
import { matchRoutes, type RouteObject } from 'react-router';

const REACT_LAZY_TYPE = Symbol.for('react.lazy');

/**
 * The shape React gives a `lazy()` component. `_init` is what React itself calls when the
 * component first renders: it starts the import and throws until it resolves. Calling it early is
 * the only way to warm a `lazy()` chunk without wrapping all ~100 route components in a preload
 * helper. React's lazy internals have kept this shape since React 16; if it ever changes, the
 * guard below makes preloading a silent no-op rather than an error.
 */
interface LazyComponent {
  $$typeof: symbol;
  _payload: unknown;
  _init: (payload: unknown) => unknown;
}

const isLazyComponent = (type: unknown): type is LazyComponent =>
  typeof type === 'object' &&
  type !== null &&
  (type as { $$typeof?: unknown }).$$typeof === REACT_LAZY_TYPE &&
  typeof (type as { _init?: unknown })._init === 'function';

const warmLazy = (element: unknown) => {
  if (!isValidElement(element)) {
    return;
  }
  const { type } = element as ReactElement;
  if (!isLazyComponent(type)) {
    return;
  }
  try {
    type._init(type._payload);
  } catch {
    // Expected: an unresolved lazy component throws its pending promise (or a failed import's
    // error, which the real render will surface with its error boundary).
  }
};

let appRoutes: RouteObject[] = [];

/** Called once by the route tree, so this module never imports it (and creates a cycle). */
export const registerPreloadRoutes = (routes: RouteObject[]) => {
  appRoutes = routes;
};

/** Start downloading the code for every lazy route component that would render `path`. */
export const preloadRoute = (path: string) => {
  const pathname = path.split(/[?#]/)[0];
  for (const { route } of matchRoutes(appRoutes, pathname) ?? []) {
    warmLazy(route.element);
  }
};
