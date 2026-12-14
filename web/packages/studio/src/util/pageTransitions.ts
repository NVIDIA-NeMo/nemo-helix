// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { resolvePath, type DataRouter, type RouterNavigateOptions, type To } from 'react-router';

const REDUCED_MOTION_QUERY = '(prefers-reduced-motion: reduce)';

/** Attribute on <html> that tells the page-transition CSS which animation to run. */
export const PAGE_TRANSITION_ATTRIBUTE = 'data-page-transition';

/**
 * - `fade`: cross-fade, for jumps between top-level views.
 * - `forward`: slide left, for moving down into a nested route.
 * - `back`: slide right, for moving up to a parent route.
 */
export type PageTransition = 'fade' | 'forward' | 'back';

const setPageTransition = (transition: PageTransition): void => {
  document.documentElement.setAttribute(PAGE_TRANSITION_ATTRIBUTE, transition);
};

const stripTrailingSlash = (pathname: string): string =>
  pathname.length > 1 && pathname.endsWith('/') ? pathname.slice(0, -1) : pathname;

const toSegments = (pathname: string): string[] => pathname.split('/').filter(Boolean);

const isAncestorPath = (ancestor: string[], descendant: string[]): boolean =>
  ancestor.length < descendant.length && ancestor.every((part, i) => part === descendant[i]);

const WORKSPACES_SEGMENT = 'workspaces';

// `/workspaces/<workspace>/<route>` is a top-level view; its key is those three segments.
const TOP_LEVEL_SEGMENT_COUNT = 3;

/**
 * Picks the animation for a move between two pathnames.
 *
 * Inside a workspace, a top-level view is `/workspaces/<workspace>/<route>`.
 * Moving to a different top-level view (or to the workspace itself, or another
 * workspace) cross-fades. Within one top-level view, going deeper
 * (`/workspaces/w/agents` to `/workspaces/w/agents/a1`) slides forward and
 * coming back up slides back. Siblings at the same depth cross-fade. Paths
 * outside a workspace use the same depth rule on the whole path.
 */
export const getPageTransition = (fromPathname: string, toPathname: string): PageTransition => {
  const from = toSegments(fromPathname);
  const to = toSegments(toPathname);

  if (from[0] === WORKSPACES_SEGMENT || to[0] === WORKSPACES_SEGMENT) {
    const topLevel = (segments: string[]) => segments.slice(0, TOP_LEVEL_SEGMENT_COUNT).join('/');
    const inSameTopLevelView =
      from.length >= TOP_LEVEL_SEGMENT_COUNT &&
      to.length >= TOP_LEVEL_SEGMENT_COUNT &&
      topLevel(from) === topLevel(to);
    if (!inSameTopLevelView) return 'fade';
  }

  if (isAncestorPath(from, to)) return 'forward';
  if (isAncestorPath(to, from)) return 'back';
  return 'fade';
};

const stripBasename = (pathname: string, basename: string | undefined): string => {
  if (!basename || basename === '/') return pathname;
  const base = stripTrailingSlash(basename);
  if (pathname === base) return '/';
  return pathname.startsWith(`${base}/`) ? pathname.slice(base.length) : pathname;
};

/**
 * Tags Back and Forward navigations with their animation. React Router replays a
 * page's view transition when the user goes back to it, but doesn't say what kind,
 * so this classifies the move on each popstate by comparing the page being left
 * with the one being restored. Returns a function that stops tracking.
 */
const trackHistoryTransition = (router: DataRouter): (() => void) => {
  const onPopState = () => {
    const from = router.state.location.pathname;
    const to = stripBasename(window.location.pathname, router.basename);
    setPageTransition(getPageTransition(from, to));
  };

  // Capture so the transition is set before React Router handles the same event
  // and while router.state still points at the page being left.
  window.addEventListener('popstate', onPopState, { capture: true });
  return () => window.removeEventListener('popstate', onPopState, { capture: true });
};

const supportsViewTransitions = (): boolean =>
  typeof document !== 'undefined' && typeof document.startViewTransition === 'function';

const prefersReducedMotion = (): boolean =>
  typeof window !== 'undefined' &&
  typeof window.matchMedia === 'function' &&
  window.matchMedia(REDUCED_MOTION_QUERY).matches;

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
): to is To => {
  if (to === null) return false;
  if (opts?.replace || (opts && isSubmission(opts))) return false;

  const targetPathname = getTargetPathname(to);
  if (targetPathname === undefined || targetPathname === '.') return false;
  // Relative targets ('..', 'details') resolve against the route tree; they
  // always leave the current page in Studio's routing.
  if (!targetPathname.startsWith('/')) return true;

  return stripTrailingSlash(targetPathname) !== stripTrailingSlash(currentPathname);
};

/** The animation for a navigation that `shouldAnimateNavigation` accepted. */
const getNavigationTransition = (to: To, currentPathname: string): PageTransition => {
  const targetPathname = getTargetPathname(to);
  if (targetPathname === undefined) return 'fade';
  // Relative targets ('..', 'details') resolve against the current path.
  const absolute = targetPathname.startsWith('/')
    ? targetPathname
    : resolvePath(targetPathname, currentPathname).pathname;
  return getPageTransition(currentPathname, absolute);
};

/**
 * Opts every page-changing navigation on `router` into a View Transition so
 * route changes animate. Covers Link, NavLink, useNavigate, <Navigate> and
 * plugin navigations without touching call sites, because all of them call
 * `router.navigate`. A caller that passes `viewTransition` explicitly wins.
 * Browsers without `document.startViewTransition` and users who prefer
 * reduced motion get plain navigations. Each transition is tagged on <html>
 * (PAGE_TRANSITION_ATTRIBUTE) so the CSS can cross-fade or slide either way.
 * Back and Forward are classified the same way, from the pages they connect.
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

    setPageTransition(getNavigationTransition(to, router.state.location.pathname));
    return navigate(to, { ...opts, viewTransition: true });
  }

  router.navigate = navigateWithPageTransition;

  if (typeof window !== 'undefined') {
    const stopTrackingTransition = trackHistoryTransition(router);
    const dispose = router.dispose.bind(router);
    router.dispose = () => {
      stopTrackingTransition();
      dispose();
    };
  }

  return router;
};
