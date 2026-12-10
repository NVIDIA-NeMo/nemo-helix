// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

// Minimal hast shape — kept local so this file doesn't pull in `@types/hast`,
// `unist-util-visit`, or `github-slugger` as direct deps. The plugin only reads
// heading elements, their text descendants, and the `id` property.
interface HastNode {
  type: string;
  tagName?: string;
  value?: string;
  properties?: Record<string, unknown>;
  children?: HastNode[];
}

const HEADING_TAGS = new Set(['h1', 'h2', 'h3', 'h4', 'h5', 'h6']);

// GitHub-style slugs keep alphabetic characters, combining marks, decimal
// digits, connector punctuation (`_`), spaces, and hyphens; everything else is
// dropped. This expresses github-slugger's generated regex (built from Unicode
// 13 data) as Unicode properties: no code point that github-slugger keeps is
// dropped here. The only differences are characters added in later Unicode
// versions, which github-slugger drops and this keeps.
const SLUG_STRIP_PATTERN = /[^\p{Alphabetic}\p{M}\p{Nd}\p{Pc} -]/gu;

const isHeading = (node: HastNode): boolean =>
  node.type === 'element' && node.tagName !== undefined && HEADING_TAGS.has(node.tagName);

const getText = (node: HastNode): string => {
  if (node.type === 'text') {
    return node.value ?? '';
  }
  return (node.children ?? []).map(getText).join('');
};

const visitHeadings = (node: HastNode, visit: (heading: HastNode) => void): void => {
  if (isHeading(node)) {
    visit(node);
  }
  for (const child of node.children ?? []) {
    visitHeadings(child, visit);
  }
};

/** `Getting Started!` → `getting-started` (GitHub heading-anchor rules). */
export const toSlug = (text: string): string =>
  text.toLowerCase().replace(SLUG_STRIP_PATTERN, '').replace(/ /g, '-');

// Gives headings GitHub-compatible ids so in-page links and README tables of
// contents resolve: `## Getting Started` → `id="getting-started"`, and repeated
// headings get `-1`, `-2`, … suffixes in document order. Headings that already
// have an id (e.g. the GFM footnotes label) and headings whose slug is empty
// are left alone.
export const rehypeHeadingIds = () => (tree: HastNode) => {
  // Same bookkeeping as github-slugger: each slug handed out is recorded, and a
  // repeated base slug bumps its counter until an unused `base-n` is found.
  const occurrences = new Map<string, number>();

  visitHeadings(tree, (heading) => {
    heading.properties ??= {};
    if (heading.properties.id) {
      return;
    }

    const base = toSlug(getText(heading));
    if (!base) {
      return;
    }

    let slug = base;
    while (occurrences.has(slug)) {
      const count = (occurrences.get(base) ?? 0) + 1;
      occurrences.set(base, count);
      slug = `${base}-${count}`;
    }
    occurrences.set(slug, 0);
    heading.properties.id = slug;
  });
};
