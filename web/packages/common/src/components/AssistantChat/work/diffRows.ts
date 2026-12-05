// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { diffArrays } from 'diff';

/** A line of one side's text. `index` is its position in that side, to look up its highlighting. */
export interface DiffLine {
  readonly index: number;
  readonly text: string;
}

export type DiffRow =
  /** A line both sides share. */
  | { readonly kind: 'context'; readonly after: DiffLine; readonly before: DiffLine }
  /** A removed line, an added line, or a removed line paired with the added line that replaces it. */
  | { readonly kind: 'change'; readonly after?: DiffLine; readonly before?: DiffLine }
  /** A run of unchanged lines left out between changes. */
  | { readonly kind: 'gap'; readonly count: number };

export const DEFAULT_CONTEXT_LINES = 3;

/** The lines of a text, without the empty line a trailing newline would add. */
export const splitDiffLines = (text: string): string[] => {
  if (!text) {
    return [];
  }
  const lines = text.replace(/\r\n?/g, '\n').split('\n');
  if (lines.at(-1) === '') {
    lines.pop();
  }
  return lines;
};

const toRows = (beforeLines: readonly string[], afterLines: readonly string[]): DiffRow[] => {
  const parts = diffArrays([...beforeLines], [...afterLines]);
  const rows: DiffRow[] = [];
  let beforeIndex = 0;
  let afterIndex = 0;

  for (let partIndex = 0; partIndex < parts.length; partIndex += 1) {
    const part = parts[partIndex];
    if (!part.added && !part.removed) {
      for (const text of part.value) {
        rows.push({
          after: { index: afterIndex++, text },
          before: { index: beforeIndex++, text },
          kind: 'context',
        });
      }
      continue;
    }

    // Gather the run of removed and added lines, so a replaced line sits beside its replacement.
    const removed: string[] = [];
    const added: string[] = [];
    while (partIndex < parts.length && (parts[partIndex].added || parts[partIndex].removed)) {
      (parts[partIndex].removed ? removed : added).push(...parts[partIndex].value);
      partIndex += 1;
    }
    partIndex -= 1;

    for (let offset = 0; offset < Math.max(removed.length, added.length); offset += 1) {
      rows.push({
        after: offset < added.length ? { index: afterIndex++, text: added[offset] } : undefined,
        before:
          offset < removed.length ? { index: beforeIndex++, text: removed[offset] } : undefined,
        kind: 'change',
      });
    }
  }
  return rows;
};

/** Keeps `contextLines` unchanged rows around each change and folds the rest into gap rows. */
const collapseContext = (rows: readonly DiffRow[], contextLines: number): DiffRow[] => {
  const keep = rows.map((row) => row.kind !== 'context');
  rows.forEach((row, index) => {
    if (row.kind === 'context') {
      return;
    }
    const from = Math.max(0, index - contextLines);
    const to = Math.min(rows.length - 1, index + contextLines);
    for (let near = from; near <= to; near += 1) {
      keep[near] = true;
    }
  });
  if (!keep.includes(false) || rows.every((row) => row.kind === 'context')) {
    return [...rows];
  }

  const collapsed: DiffRow[] = [];
  let index = 0;
  while (index < rows.length) {
    if (keep[index]) {
      collapsed.push(rows[index]);
      index += 1;
      continue;
    }
    let end = index;
    while (end < rows.length && !keep[end]) {
      end += 1;
    }
    // A gap row that stands for a single line saves nothing, so show that line instead.
    if (end - index === 1) {
      collapsed.push(rows[index]);
    } else {
      collapsed.push({ count: end - index, kind: 'gap' });
    }
    index = end;
  }
  return collapsed;
};

/**
 * The rows of a side-by-side diff of two texts: each line is a context line, a change, or a gap
 * standing in for unchanged lines far from any change.
 */
export const getDiffRows = (
  before: string,
  after: string,
  contextLines: number = DEFAULT_CONTEXT_LINES
): DiffRow[] =>
  collapseContext(toRows(splitDiffLines(before), splitDiffLines(after)), contextLines);
