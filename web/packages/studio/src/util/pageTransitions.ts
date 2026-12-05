// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import type { DataRouter, RouterNavigateOptions, To } from 'react-router';

const REDUCED_MOTION_QUERY = '(prefers-reduced-motion: reduce)';

const supportsViewTransitions = (): boolean =>
  typeof document !== 'undefined' && typeof document.startViewTransition === 'function';

const prefersReducedMotion = (): boolean =>
  typeof window !== 'undefined' &&
  typeof window.matchMedia === 'function' &&
  window.matchMedia(REDUCED_MOTION_QUERY).matches;

const stripTrailingSlash = (pathname: string): string =>
  pathname.length > 1 && pathname.endsWith('/') ? pathname.slice(0, -1) : pathname;

// The pathname `to` points at, or undefined when it only changes the search or hash.
const getTargetPathname = (to: To): string | undefined => {
  const pathname = typeof to === 'string' ? to.split(/[?#]/)[0] : to.pathname;
  return pathname ? pathname : undefined;
};

const isSubmission = (opts: RouterNavigateOptions): boolean =>
  'formMethod' in opts || 'formData' in opts || 'body' in opts;

/**
 * Whether a navigation is a page change worth cross-fading. Search/hash-only
 * updates (filters, pagination, tabs), `replace` redirects, and form
 * submissions keep the page in place, so they stay instant.
 */
export const shouldAnimateNavigation = (
  to: To | null,
  opts: RouterNavigateOptions | undefined,
  currentPathname: string
): boolean => {
  if (to === null) return false;
  if (opts?.replace || (opts && isSubmission(opts))) return false;

  const targetPathname = getTargetPathname(to);
  if (targetPathname === undefined || targetPathname === '.') return false;
  // Relative targets ('..', 'details') resolve against the route tree; they
  // always leave the current page in Studio's routing.
  if (!targetPathname.startsWith('/')) return true;

  return stripTrailingSlash(targetPathname) !== stripTrailingSlash(currentPathname);
};

/**
 * Opts every page-changing navigation on `router` into a View Transition so
 * route changes cross-fade. Covers Link, NavLink, useNavigate, <Navigate> and
 * plugin navigations without touching call sites, because all of them call
 * `router.navigate`. A caller that passes `viewTransition` explicitly wins.
 * Browsers without `document.startViewTransition` and users who prefer
 * reduced motion get plain navigations.
 */
export const enablePageTransitions = (router: DataRouter): DataRouter => {
  const navigate = router.navigate.bind(router);

  function navigateWithPageTransition(to: number): Promise<void>;
  function navigateWithPageTransition(to: To | null, opts?: RouterNavigateOptions): Promise<void>;
  function navigateWithPageTransition(
    to: number | To | null,
    opts?: RouterNavigateOptions
  ): Promise<void> {
    if (typeof to === 'number') return navigate(to);

    if (
      opts?.viewTransition !== undefined ||
      !supportsViewTransitions() ||
      prefersReducedMotion() ||
      !shouldAnimateNavigation(to, opts, router.state.location.pathname)
    ) {
      return navigate(to, opts);
    }

    return navigate(to, { ...opts, viewTransition: true });
  }

  router.navigate = navigateWithPageTransition;
  return router;
};
