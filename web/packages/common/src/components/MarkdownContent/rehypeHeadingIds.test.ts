// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import {
  rehypeHeadingIds,
  toSlug,
} from '@nemo/common/src/components/MarkdownContent/rehypeHeadingIds';

interface TestNode {
  type: string;
  tagName?: string;
  value?: string;
  properties?: Record<string, unknown>;
  children?: TestNode[];
}

const text = (value: string): TestNode => ({ type: 'text', value });
const heading = (
  tagName: string,
  children: TestNode[],
  properties: Record<string, unknown> = {}
): TestNode => ({ type: 'element', tagName, properties, children });
const root = (...children: TestNode[]): TestNode => ({ type: 'root', children });

const idsOf = (tree: TestNode): unknown[] =>
  (tree.children ?? []).map((child) => child.properties?.id);

describe('toSlug', () => {
  // Expected values are github-slugger 2.0.0 output, so README anchors written
  // for GitHub resolve in Studio.
  it.each([
    ['Getting Started', 'getting-started'],
    ['API & SDK', 'api--sdk'],
    ['Hello, World!', 'hello-world'],
    ["What's new?", 'whats-new'],
    ['v1.2.3 Release', 'v123-release'],
    ['foo_bar-baz', 'foo_bar-baz'],
    ['Mixed_Case-HEADING', 'mixed_case-heading'],
    ['  leading', '--leading'],
    ['Café', 'café'],
    ['Ünïcödé Héadïng', 'ünïcödé-héadïng'],
    ['日本語の見出し', '日本語の見出し'],
    ['Привет мир', 'привет-мир'],
    ['Emoji 🚀 Launch', 'emoji--launch'],
    ['x² + y²', 'x--y'],
    ['½ fraction', '-fraction'],
    ['Ⓐ circled letter', 'ⓐ-circled-letter'],
  ])('%j → %j', (input, expected) => {
    expect(toSlug(input)).toBe(expected);
  });
});

describe('rehypeHeadingIds', () => {
  it('sets slug ids on h1–h6 only', () => {
    const tree = root(
      heading('h1', [text('Title')]),
      heading('h6', [text('Deep')]),
      heading('p', [text('Not a heading')])
    );
    rehypeHeadingIds()(tree);
    expect(idsOf(tree)).toEqual(['title', 'deep', undefined]);
  });

  it('uses the text of nested inline elements', () => {
    const tree = root(
      heading('h2', [text('Use '), heading('code', [text('nemo run')]), text(' now')])
    );
    rehypeHeadingIds()(tree);
    expect(idsOf(tree)).toEqual(['use-nemo-run-now']);
  });

  it('de-duplicates repeated slugs the way github-slugger does', () => {
    const tree = root(
      heading('h2', [text('Usage')]),
      heading('h2', [text('Usage')]),
      heading('h2', [text('Usage-1')]),
      heading('h2', [text('Usage')]),
      heading('h2', [text('API')]),
      heading('h2', [text('api')])
    );
    rehypeHeadingIds()(tree);
    expect(idsOf(tree)).toEqual(['usage', 'usage-1', 'usage-1-1', 'usage-2', 'api', 'api-1']);
  });

  it('keeps existing ids and does not count them as used', () => {
    const tree = root(
      heading('h2', [text('Footnotes')], { id: 'footnote-label' }),
      heading('h2', [text('Footnotes')])
    );
    rehypeHeadingIds()(tree);
    expect(idsOf(tree)).toEqual(['footnote-label', 'footnotes']);
  });

  it('skips headings whose slug is empty', () => {
    const tree = root(heading('h2', [text('🚀')]));
    rehypeHeadingIds()(tree);
    expect(idsOf(tree)).toEqual([undefined]);
  });

  it('starts fresh on every render', () => {
    const transform = rehypeHeadingIds();
    const first = root(heading('h2', [text('Usage')]));
    const second = root(heading('h2', [text('Usage')]));
    transform(first);
    transform(second);
    expect(idsOf(second)).toEqual(['usage']);
  });
});
