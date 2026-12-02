// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { Blockquote } from '@nemo/common/src/components/MarkdownContent/components/Blockquote';
import { CodeBlock } from '@nemo/common/src/components/MarkdownContent/components/CodeBlock';
import { Anchor, Divider, Text } from '@nvidia/foundations-react-core';
import cn from 'classnames';
import type { Components } from 'react-markdown';

// Map of HTML tag → React renderer used by react-markdown. Trivial markup
// wrappers stay inline; non-trivial handlers (`code`, `blockquote`) are
// extracted into their own component files.
export const markdownComponents: Components = {
  // Headings render Foundations typography on a semantic heading element via
  // radix's `asChild` pattern. `id` (from rehypeHeadingIds) and `className` (e.g. the
  // `sr-only` GFM footnotes label) are passed through so in-page anchors resolve.
  h1: ({ children, id, className }) => (
    <Text asChild kind="title/2xl">
      <h1 id={id} className={cn('mb-density-lg scroll-mt-6', className)}>
        {children}
      </h1>
    </Text>
  ),
  h2: ({ children, id, className }) => (
    <Text asChild kind="title/xl">
      <h2 id={id} className={cn('mb-density-md mt-density-xl scroll-mt-6', className)}>
        {children}
      </h2>
    </Text>
  ),
  h3: ({ children, id, className }) => (
    <Text asChild kind="title/lg">
      <h3 id={id} className={cn('mb-density-sm mt-density-lg scroll-mt-6', className)}>
        {children}
      </h3>
    </Text>
  ),
  h4: ({ children, id, className }) => (
    <Text asChild kind="title/md">
      <h4 id={id} className={cn('mb-density-sm mt-density-lg scroll-mt-6', className)}>
        {children}
      </h4>
    </Text>
  ),
  h5: ({ children, id, className }) => (
    <Text asChild kind="title/sm">
      <h5 id={id} className={cn('mb-density-sm mt-density-lg scroll-mt-6', className)}>
        {children}
      </h5>
    </Text>
  ),
  h6: ({ children, id, className }) => (
    <Text asChild kind="title/xs">
      <h6 id={id} className={cn('mb-density-sm mt-density-lg scroll-mt-6', className)}>
        {children}
      </h6>
    </Text>
  ),

  p: ({ children }) => (
    <Text asChild kind="body/regular/md">
      <p className="mb-density-lg">{children}</p>
    </Text>
  ),

  // Same-page links (`#usage`, footnotes) stay in the current tab; MarkdownContent
  // intercepts the click and scrolls within its own container. Everything else
  // opens in a new tab.
  a: ({ href, id, children }) =>
    href?.startsWith('#') ? (
      <Anchor href={href} id={id}>
        {children}
      </Anchor>
    ) : (
      <Anchor href={href} id={id} target="_blank" rel="noopener noreferrer">
        {children}
      </Anchor>
    ),

  code: CodeBlock,
  pre: ({ children }) => <>{children}</>,

  ul: ({ children, className }) => (
    <ul className={cn('mb-density-lg list-disc pl-density-lg', className)}>{children}</ul>
  ),
  ol: ({ children, className }) => (
    <ol className={cn('mb-density-lg list-decimal pl-density-lg', className)}>{children}</ol>
  ),
  li: ({ children, className, id }) => (
    <li id={id} className={cn('mb-density-xs', className)}>
      {children}
    </li>
  ),

  table: ({ children }) => (
    <table className="mb-density-md min-w-full table-auto rounded-lg border border-base">
      {children}
    </table>
  ),
  thead: ({ children }) => <thead className="bg-surface-sunken">{children}</thead>,
  tr: ({ children }) => <tr className="border-t border-base">{children}</tr>,
  th: ({ children }) => (
    <th className="px-density-md py-density-sm text-left font-semibold">{children}</th>
  ),
  td: ({ children }) => (
    <td className="px-density-md py-density-sm text-left align-top">{children}</td>
  ),

  hr: () => <Divider className="my-density-lg" />,
  img: ({ src, alt }) => <img src={src} alt={alt ?? ''} className="max-w-full" />,

  blockquote: Blockquote,
};
