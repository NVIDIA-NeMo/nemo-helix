// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import type { DataRouter, RouterNavigateOptions, To } from 'react-router';

const REDUCED_MOTION_QUERY = '(prefers-reduced-motion: reduce)';

/** Attribute on <html> that tells the page-transition CSS which way to slide. */
export const NAV_DIRECTION_ATTRIBUTE = 'data-nav-direction';

export type NavDirection = 'forward' | 'back';

const setNavDirection = (direction: NavDirection): void => {
  document.documentElement.setAttribute(NAV_DIRECTION_ATTRIBUTE, direction);
};

// React Router's browser history stores the entry's position as `idx` in history.state.
const getHistoryIndex = (state: unknown): number | undefined =>
  typeof state === 'object' && state !== null && 'idx' in state && typeof state.idx === 'number'
    ? state.idx
    : undefined;

/**
 * Marks Back and Forward navigations with their direction. React Router replays a
 * page's view transition when the user goes back to it, but doesn't say which way
 * they went, so this compares the history position before and after each popstate.
 * Returns a function that stops tracking.
 */
const trackHistoryDirection = (router: DataRouter): (() => void) => {
  let currentIndex = getHistoryIndex(window.history.state);

  const onPopState = (event: PopStateEvent) => {
    const nextIndex = getHistoryIndex(event.state);
    const isBack =
      nextIndex !== undefined && currentIndex !== undefined && nextIndex < currentIndex;
    setNavDirection(isBack ? 'back' : 'forward');
  };

  // Capture so the direction is set before React Router handles the same event.
  window.addEventListener('popstate', onPopState, { capture: true });
  const unsubscribe = router.subscribe(() => {
    currentIndex = getHistoryIndex(window.history.state);
  });

  return () => {
    window.removeEventListener('popstate', onPopState, { capture: true });
    unsubscribe();
  };
};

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
 * route changes slide. Covers Link, NavLink, useNavigate, <Navigate> and
 * plugin navigations without touching call sites, because all of them call
 * `router.navigate`. A caller that passes `viewTransition` explicitly wins.
 * Browsers without `document.startViewTransition` and users who prefer
 * reduced motion get plain navigations. Back and Forward are tagged with their
 * direction (NAV_DIRECTION_ATTRIBUTE) so the slide can run the other way.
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

    setNavDirection('forward');
    return navigate(to, { ...opts, viewTransition: true });
  }

  router.navigate = navigateWithPageTransition;

  if (typeof window !== 'undefined') {
    const stopTrackingDirection = trackHistoryDirection(router);
    const dispose = router.dispose.bind(router);
    router.dispose = () => {
      stopTrackingDirection();
      dispose();
    };
  }

  return router;
};
