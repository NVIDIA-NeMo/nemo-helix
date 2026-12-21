// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { parseSampleRecords, sampleRecords } from '@nemo/common/src/utils/parseSampleRecords';

describe('parseSampleRecords', () => {
  describe('csv', () => {
    it('uses the header row as column names and keeps values as text', () => {
      const text = 'sepal_length,species\n5.1,setosa\n6.2,virginica\n';
      expect(parseSampleRecords(text, 'csv')).toEqual([
        { sepal_length: '5.1', species: 'setosa' },
        { sepal_length: '6.2', species: 'virginica' },
      ]);
    });

    it('keeps a quoted cell that spans lines as one record', () => {
      const text = 'id,review\n1,"great\nmovie"\n2,"has a, comma"\n';
      expect(parseSampleRecords(text, 'csv')).toEqual([
        { id: '1', review: 'great\nmovie' },
        { id: '2', review: 'has a, comma' },
      ]);
    });

    it('skips blank lines and handles CRLF line endings', () => {
      const text = 'a,b\r\n1,2\r\n\r\n3,4\r\n';
      expect(parseSampleRecords(text, 'csv')).toEqual([
        { a: '1', b: '2' },
        { a: '3', b: '4' },
      ]);
    });

    it('drops a last row cut off inside an open quote', () => {
      const text = 'id,review\n1,ok\n2,"this preview was trunc';
      expect(parseSampleRecords(text, 'csv')).toEqual([{ id: '1', review: 'ok' }]);
    });

    it('returns no records for a header-only file', () => {
      expect(parseSampleRecords('a,b\n', 'csv')).toEqual([]);
    });
  });

  describe('json', () => {
    it('treats a pretty-printed array as one record per element', () => {
      const text = JSON.stringify([{ a: 1 }, { a: 2, b: 'x' }], null, 2);
      expect(parseSampleRecords(text, 'json')).toEqual([{ a: 1 }, { a: 2, b: 'x' }]);
    });

    it('treats a single JSON object as one record', () => {
      expect(parseSampleRecords('{\n  "a": 1\n}', 'json')).toEqual([{ a: 1 }]);
    });

    it('returns undefined for JSONL so the caller can sample lines', () => {
      expect(parseSampleRecords('{"a":1}\n{"a":2}\n', 'json')).toBeUndefined();
    });

    it('returns undefined for a document cut off mid-array', () => {
      expect(parseSampleRecords('[{"a":1},{"a":', 'json')).toBeUndefined();
    });
  });
});

describe('sampleRecords', () => {
  const records = ['r0', 'r1', 'r2', 'r3', 'r4'];

  it('takes the first rows for head and the last rows for tail', () => {
    expect(sampleRecords(records, 'head', 2)).toEqual(['r0', 'r1']);
    expect(sampleRecords(records, 'tail', 2)).toEqual(['r3', 'r4']);
  });

  it('keeps original order for a random sample', () => {
    const sample = sampleRecords(records, 'random', 3);
    expect(sample).toHaveLength(3);
    expect(sample).toEqual([...sample].sort());
  });
});
