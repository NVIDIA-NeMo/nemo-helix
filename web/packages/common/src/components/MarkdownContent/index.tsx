// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import {
  findFragmentTarget,
  focusFragmentTarget,
  getFragment,
} from '@nemo/common/src/components/MarkdownContent/anchors';
import { markdownComponents } from '@nemo/common/src/components/MarkdownContent/components/markdownComponents';
import { rehypeHeadingIds } from '@nemo/common/src/components/MarkdownContent/rehypeHeadingIds';
import { remarkCallouts } from '@nemo/common/src/components/MarkdownContent/remarkCallouts';
import { TextContent } from '@nvidia/foundations-react-core';
import cn from 'classnames';
import { type FC, useEffect, useRef } from 'react';
import Markdown from 'react-markdown';
import remarkGfm from 'remark-gfm';

export interface MarkdownContentProps {
  content: string;
  className?: string;
  /**
   * Drop markdown images (`![](…)`) instead of rendering them. Use for
   * untrusted, user/agent-authored content: an `<img src>` pointing at an
   * attacker-controlled host would make every viewer's browser fetch it,
   * leaking their IP + request metadata (CWE-200). `skipHtml` does not cover
   * markdown image syntax, so this is the guard for it.
   */
  disableImages?: boolean;
}

export const MarkdownContent: FC<MarkdownContentProps> = ({
  content,
  className,
  disableImages,
}) => {
  const containerRef = useRef<HTMLDivElement>(null);
  // Fragment and element we last scrolled to, so the location-hash effect fires
  // once per hash and doesn't pull the user back on unrelated re-renders. The
  // element is kept so that a remounted target (e.g. content → loading → content)
  // is scrolled to again.
  const lastScrolledRef = useRef<{ fragment: string; element: HTMLElement } | undefined>(undefined);

  // Same-page link clicks: scroll inside this container instead of letting the
  // browser look for the id document-wide, and record the hash without navigating.
  useEffect(() => {
    const container = containerRef.current;
    if (!container) {
      return;
    }

    const handleClick = (event: MouseEvent) => {
      if (
        event.defaultPrevented ||
        event.button !== 0 ||
        event.metaKey ||
        event.ctrlKey ||
        event.shiftKey ||
        event.altKey
      ) {
        return;
      }
      const link = event.target instanceof Element ? event.target.closest('a') : null;
      if (!link || !container.contains(link)) {
        return;
      }
      const href = link.getAttribute('href');
      if (!href?.startsWith('#')) {
        return;
      }

      // Never let a same-page link fall through to the browser: it would change
      // the page-wide hash and could jump to a matching id outside this content.
      event.preventDefault();
      const fragment = getFragment(href);
      const target = fragment ? findFragmentTarget(container, fragment) : undefined;
      if (!fragment || !target) {
        return;
      }

      target.scrollIntoView({ block: 'start' });
      focusFragmentTarget(target);
      lastScrolledRef.current = { fragment, element: target };
      // Keep history.state as-is: React Router stores its location key there.
      window.history.replaceState(window.history.state, '', href);
    };

    container.addEventListener('click', handleClick);
    return () => container.removeEventListener('click', handleClick);
  }, []);

  // Deep links / reloads: the browser's own scroll-to-hash runs at page load,
  // usually before async content (a fetched README, a file preview) renders.
  // Retry when content arrives or the hash changes.
  useEffect(() => {
    const scrollToLocationHash = () => {
      const container = containerRef.current;
      const fragment = getFragment(window.location.hash);
      if (!container || !fragment) {
        return;
      }
      const last = lastScrolledRef.current;
      if (last?.fragment === fragment && last.element.isConnected) {
        return;
      }
      const target = findFragmentTarget(container, fragment);
      if (!target) {
        return;
      }
      target.scrollIntoView({ block: 'start' });
      lastScrolledRef.current = { fragment, element: target };
    };

    scrollToLocationHash();
    window.addEventListener('hashchange', scrollToLocationHash);
    return () => window.removeEventListener('hashchange', scrollToLocationHash);
  }, [content]);

  const components = disableImages
    ? { ...markdownComponents, img: () => null }
    : markdownComponents;
  // TextContent applies KUI typography and spacing to the semantic HTML that
  // react-markdown emits; nested KUI components keep their own styles. It does
  // not sanitize, which is fine because `skipHtml` drops raw HTML.
  // `scroll-mt-6` on every id target (headings from rehypeHeadingIds, GFM
  // footnotes) keeps in-page anchors clear of the top edge.
  return (
    <TextContent ref={containerRef} className={cn('max-w-none [&_[id]]:scroll-mt-6', className)}>
      <Markdown
        remarkPlugins={[remarkGfm, remarkCallouts]}
        rehypePlugins={[rehypeHeadingIds]}
        skipHtml
        components={components}
      >
        {content}
      </Markdown>
    </TextContent>
  );
};
