// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { Blockquote } from '@nemo/common/src/components/MarkdownContent/components/Blockquote';
import { CodeBlock } from '@nemo/common/src/components/MarkdownContent/components/CodeBlock';
import {
  Anchor,
  Divider,
  TableBody,
  TableDataCell,
  TableHead,
  TableHeaderCell,
  TableRoot,
  TableRow,
} from '@nvidia/foundations-react-core';
import type { CSSProperties } from 'react';
import type { Components } from 'react-markdown';

type CellAlign = 'left' | 'center' | 'right';

// react-markdown passes GFM column alignment (`| :---: |`) as an inline
// `text-align` style; KUI table cells take it as the `align` prop instead.
const toCellAlign = (style: CSSProperties | undefined): CellAlign | undefined => {
  const textAlign = style?.textAlign;
  return textAlign === 'left' || textAlign === 'center' || textAlign === 'right'
    ? textAlign
    : undefined;
};

// Map of HTML tag → React renderer used by react-markdown. Headings, paragraphs
// and lists are not mapped: they render as plain semantic HTML and take their
// typography and spacing from the surrounding KUI `TextContent`. Only elements
// that render as KUI components (which keep their own styles inside
// `TextContent`) or need behaviour are listed here.
export const markdownComponents: Components = {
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

  // `TextContent` does not style tables, so GFM tables render as KUI Table
  // primitives.
  table: ({ children }) => (
    <TableRoot layout="auto" density="compact" cellHeight="dense" className="mb-density-md">
      {children}
    </TableRoot>
  ),
  thead: ({ children }) => <TableHead>{children}</TableHead>,
  tbody: ({ children }) => <TableBody>{children}</TableBody>,
  tr: ({ children }) => <TableRow>{children}</TableRow>,
  th: ({ children, style }) => (
    <TableHeaderCell align={toCellAlign(style)}>{children}</TableHeaderCell>
  ),
  td: ({ children, style }) => <TableDataCell align={toCellAlign(style)}>{children}</TableDataCell>,

  hr: () => <Divider className="my-density-lg" />,
  img: ({ src, alt }) => <img src={src} alt={alt ?? ''} className="max-w-full" />,

  blockquote: Blockquote,
};
