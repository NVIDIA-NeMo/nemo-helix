// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import {
  getDiffRows,
  splitDiffLines,
} from '@nemo/common/src/components/AssistantChat/work/diffRows';

describe('splitDiffLines', () => {
  it('drops the empty line a trailing newline adds and normalizes line endings', () => {
    expect(splitDiffLines('a\r\nb\n')).toEqual(['a', 'b']);
    expect(splitDiffLines('a\n\nb')).toEqual(['a', '', 'b']);
  });

  it('returns no lines for empty text', () => {
    expect(splitDiffLines('')).toEqual([]);
  });
});

describe('getDiffRows', () => {
  it('pairs a replaced line with its replacement', () => {
    expect(getDiffRows('const retries = 1;', 'const retries = 3;')).toEqual([
      {
        after: { index: 0, text: 'const retries = 3;' },
        before: { index: 0, text: 'const retries = 1;' },
        kind: 'change',
      },
    ]);
  });

  it('keeps unchanged lines as context on both sides', () => {
    expect(getDiffRows('a\nb\nc', 'a\nB\nc')).toEqual([
      { after: { index: 0, text: 'a' }, before: { index: 0, text: 'a' }, kind: 'context' },
      {
        after: { index: 1, text: 'B' },
        before: { index: 1, text: 'b' },
        kind: 'change',
      },
      { after: { index: 2, text: 'c' }, before: { index: 2, text: 'c' }, kind: 'context' },
    ]);
  });

  it('leaves the other side empty when lines are only added or only removed', () => {
    const [added] = getDiffRows('', 'new line');
    expect(added).toEqual({
      after: { index: 0, text: 'new line' },
      before: undefined,
      kind: 'change',
    });

    const [removed] = getDiffRows('old line', '');
    expect(removed).toEqual({
      after: undefined,
      before: { index: 0, text: 'old line' },
      kind: 'change',
    });
  });

  it('lines up a longer replacement with empty cells for the extra lines', () => {
    const rows = getDiffRows('x', 'x1\nx2\nx3');
    expect(rows).toHaveLength(3);
    expect(rows.map((row) => row.kind)).toEqual(['change', 'change', 'change']);
    expect(rows[1]).toEqual({ after: { index: 1, text: 'x2' }, before: undefined, kind: 'change' });
  });

  it('folds unchanged lines far from a change into a gap row', () => {
    const lines = Array.from({ length: 20 }, (_, index) => `line ${index}`);
    const changed = [...lines];
    changed[10] = 'line ten';

    const rows = getDiffRows(lines.join('\n'), changed.join('\n'), 2);

    expect(rows.map((row) => row.kind)).toEqual([
      'gap',
      'context',
      'context',
      'change',
      'context',
      'context',
      'gap',
    ]);
    expect(rows[0]).toEqual({ count: 8, kind: 'gap' });
    expect(rows.at(-1)).toEqual({ count: 7, kind: 'gap' });
  });

  it('shows a single unchanged line instead of a gap row for one line', () => {
    const lines = ['a', 'b', 'c', 'd', 'e'];
    const changed = ['A', 'b', 'c', 'd', 'E'];
    const rows = getDiffRows(lines.join('\n'), changed.join('\n'), 1);

    // 'b' and 'd' touch a change; 'c' is the only line left out, so it stays.
    expect(rows.some((row) => row.kind === 'gap')).toBe(false);
    expect(rows).toHaveLength(5);
  });

  it('keeps every line when nothing changed', () => {
    const rows = getDiffRows('a\nb\nc\nd\ne\nf\ng\nh', 'a\nb\nc\nd\ne\nf\ng\nh');
    expect(rows).toHaveLength(8);
    expect(rows.every((row) => row.kind === 'context')).toBe(true);
  });
});
