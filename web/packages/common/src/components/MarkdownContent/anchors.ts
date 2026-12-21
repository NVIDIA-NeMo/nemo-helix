// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

/**
 * Returns the decoded fragment for a same-page href (`#getting-started` →
 * `getting-started`), or `undefined` for anything else, including a bare `#`.
 * Falls back to the raw fragment when it is not valid percent-encoding.
 */
export const getFragment = (href: string | null | undefined): string | undefined => {
  if (!href?.startsWith('#') || href.length < 2) {
    return undefined;
  }
  const raw = href.slice(1);
  try {
    return decodeURIComponent(raw);
  } catch {
    return raw;
  }
};

/**
 * Finds the element whose `id` equals `fragment` inside `container`.
 *
 * Scoped to the container so that a duplicate slug in another MarkdownContent
 * instance, or an id in Studio's own UI, is never matched. Compares `id`
 * directly rather than building a selector, so ids need no CSS escaping.
 */
export const findFragmentTarget = (
  container: HTMLElement,
  fragment: string
): HTMLElement | undefined =>
  Array.from(container.querySelectorAll<HTMLElement>('[id]')).find((el) => el.id === fragment);

/**
 * Moves keyboard focus to an in-page anchor target without scrolling, mirroring
 * what the browser does for native fragment navigation (which we preventDefault).
 * Headings and list items are not focusable by default, so they get
 * `tabindex="-1"`: focusable by script, but not added to the tab order.
 */
export const focusFragmentTarget = (target: HTMLElement): void => {
  if (target.tabIndex < 0 && !target.hasAttribute('tabindex')) {
    target.setAttribute('tabindex', '-1');
  }
  target.focus({ preventScroll: true });
};
