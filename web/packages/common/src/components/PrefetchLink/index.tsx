// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { prefetchRoute } from '@nemo/common/src/utils/prefetchRoute';
import type { ComponentPropsWithRef, FocusEventHandler, MouseEventHandler } from 'react';
import {
  type RelativeRoutingType,
  Link as RouterLink,
  NavLink as RouterNavLink,
  type To,
  useResolvedPath,
} from 'react-router';

// A scheme (`https:`, `mailto:`) or a protocol-relative `//host` leaves the app.
const LEAVES_APP = /^([a-z][a-z\d+.-]*:|\/\/)/i;

interface PrefetchProps {
  to: To;
  relative?: RelativeRoutingType;
  reloadDocument?: boolean;
  onMouseEnter?: MouseEventHandler<HTMLAnchorElement>;
  onFocus?: FocusEventHandler<HTMLAnchorElement>;
}

/**
 * Hover and focus handlers that prefetch the code of the page `to` opens, resolved the way the
 * router resolves it, so a relative `to` prefetches the page the click would open. The caller's own
 * handlers still run. A link that leaves the app or reloads the document gets them unchanged.
 */
const usePrefetchHandlers = ({
  to,
  relative,
  reloadDocument,
  onMouseEnter,
  onFocus,
}: PrefetchProps) => {
  const { pathname } = useResolvedPath(to, { relative });
  if (reloadDocument || (typeof to === 'string' && LEAVES_APP.test(to))) {
    return { onMouseEnter, onFocus };
  }
  return {
    onMouseEnter: ((event) => {
      onMouseEnter?.(event);
      prefetchRoute(pathname);
    }) satisfies MouseEventHandler<HTMLAnchorElement>,
    onFocus: ((event) => {
      onFocus?.(event);
      prefetchRoute(pathname);
    }) satisfies FocusEventHandler<HTMLAnchorElement>,
  };
};

/** React Router's `Link`, plus: hovering or focusing it starts loading its page's code. */
export const Link = (props: ComponentPropsWithRef<typeof RouterLink>) => {
  const handlers = usePrefetchHandlers(props);
  return <RouterLink {...props} {...handlers} />;
};

/** React Router's `NavLink`, plus: hovering or focusing it starts loading its page's code. */
export const NavLink = (props: ComponentPropsWithRef<typeof RouterNavLink>) => {
  const handlers = usePrefetchHandlers(props);
  return <RouterNavLink {...props} {...handlers} />;
};
