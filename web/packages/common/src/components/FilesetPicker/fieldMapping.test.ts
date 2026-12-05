// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import {
  autoSelectMapping,
  detectColumns,
  getColumnPreview,
  isPartialColumn,
} from '@nemo/common/src/components/FilesetPicker/fieldMapping';

describe('detectColumns', () => {
  it('returns the union of keys in first-seen order', () => {
    expect(
      detectColumns([
        { b: 1, a: 2 },
        { c: 3, a: 4 },
        { d: 5, b: 6 },
      ])
    ).toEqual(['b', 'a', 'c', 'd']);
  });

  it('returns no columns for no rows', () => {
    expect(detectColumns([])).toEqual([]);
  });
});

describe('isPartialColumn', () => {
  it.each([
    ['present in some rows only', [{ a: 1 }, {}], true],
    ['present in all rows', [{ a: 1 }, { a: null }], false],
    ['present in no rows', [{ b: 1 }, {}], false],
    ['no rows', [], false],
  ])('%s -> %s', (_name, rows, expected) => {
    expect(isPartialColumn(rows as Record<string, unknown>[], 'a')).toBe(expected);
  });
});

describe('getColumnPreview', () => {
  const textOf = (value: unknown) => getColumnPreview([{ c: value }], 'c').text;

  it('headlines with row number and column using a middle dot', () => {
    expect(getColumnPreview([{ c: 'x' }], 'c').heading).toBe('Row 1 \u00b7 c');
  });

  it.each([
    ['string as-is', 'hello', 'hello'],
    ['number', 5, '5'],
    ['boolean', true, 'true'],
    ['object', { a: 1 }, '{"a":1}'],
    ['array', [1, 2], '[1,2]'],
    ['null', null, 'null'],
    ['empty string', '', 'Empty string'],
    ['bigint', BigInt('9007199254740993'), '9007199254740993'],
  ])('renders %s', (_name, value, expected) => {
    expect(textOf(value)).toBe(expected);
  });

  it.each([
    ['an object containing an array', { ids: [BigInt('9007199254740993'), BigInt(2)] }],
    ['an array', [BigInt('9007199254740993')]],
  ])('renders a nested bigint inside %s without throwing', (_name, value) => {
    expect(() => textOf(value)).not.toThrow();
    expect(textOf(value)).toContain('9007199254740993');
  });

  it('reports a column absent from row 1, even if later rows have it', () => {
    expect(getColumnPreview([{ a: 1 }, { c: 'x' }], 'c').text).toBe('Column missing in this row');
  });

  it('reports no sample row when there are no rows', () => {
    expect(getColumnPreview([], 'c').text).toBe('No sample row available');
  });

  it('uses only the first row', () => {
    expect(getColumnPreview([{ c: 'first' }, { c: 'second' }], 'c').text).toBe('first');
  });

  it('truncates strings over 320 chars with an ellipsis', () => {
    expect(textOf('a'.repeat(321))).toBe('a'.repeat(320) + '\u2026');
  });

  it('leaves a 320-char string untouched', () => {
    expect(textOf('a'.repeat(320))).toBe('a'.repeat(320));
  });
});

describe('autoSelectMapping', () => {
  it('maps only exact, case-sensitive matches', () => {
    expect(autoSelectMapping(['input', 'reference', 'Label'], ['input', 'label', 'x'])).toEqual({
      input: 'input',
    });
  });

  it('returns an empty mapping when there are no columns', () => {
    expect(autoSelectMapping(['input'], [])).toEqual({});
  });
});
