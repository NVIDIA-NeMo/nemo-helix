// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { parseSampleRows } from '@nemo/common/src/utils/sampleRows';

const TEN_ROWS =
  'UEFSMRUGFbQBFWhcFRQVABUUFQAVABUAAABaIAUAAAByb3ctMBEJADERCQAyEQkAMxEJADQRCQA1EQkANhEJADcRCSQ4BQAAAHJvdy05FQQZLEgEcm9vdBUCABUMJQAYAW4lAAAWFBkcGRwmCBwVDBkVABkYAW4VAhYUFpQBFpQBJgg8NgAoBXJvdy05GAVyb3ctMAAZHBUGFQAVAgAAABaUARYUACgJaHlwYXJxdWV0AGQAAABQQVIx';
const tenRows = () => new Blob([Uint8Array.from(atob(TEN_ROWS), (char) => char.charCodeAt(0))]);

const lines = (count: number) =>
  Array.from({ length: count }, (_, i) => JSON.stringify({ i })).join('\n');

describe('parseSampleRows', () => {
  it('reads one row per JSONL line', async () => {
    const rows = await parseSampleRows('a.jsonl', new Blob(['{"a":1}\n{"a":2}\n']));
    expect(rows).toEqual([{ a: 1 }, { a: 2 }]);
  });

  it('skips invalid JSONL lines', async () => {
    const rows = await parseSampleRows('a.jsonl', new Blob(['{"a":1}\n{oops\n{"a":3}']));
    expect(rows).toEqual([{ a: 1 }, { a: 3 }]);
  });

  it.each(['42', '[1]'])('turns valid non-object JSONL line %s into an empty row', async (line) => {
    const rows = await parseSampleRows('a.jsonl', new Blob([`{"a":1}\n${line}`]));
    expect(rows).toEqual([{ a: 1 }, {}]);
  });

  it('treats .ndjson as JSONL and lowercases the extension', async () => {
    const rows = await parseSampleRows('DIR/A.NDJSON', new Blob(['{"a":1}']));
    expect(rows).toEqual([{ a: 1 }]);
  });

  it('reads CSV headers as column names with string values', async () => {
    const rows = await parseSampleRows('a.csv', new Blob(['prompt,n\nhi,1\nyo,2\n']));
    expect(rows).toEqual([
      { prompt: 'hi', n: '1' },
      { prompt: 'yo', n: '2' },
    ]);
  });

  it('reads a JSON array of objects', async () => {
    const rows = await parseSampleRows('a.json', new Blob(['[{"a":1},{"a":2}]']));
    expect(rows).toEqual([{ a: 1 }, { a: 2 }]);
  });

  it('reads a single JSON object as one row', async () => {
    const rows = await parseSampleRows('a.json', new Blob(['{"a":1}']));
    expect(rows).toEqual([{ a: 1 }]);
  });

  it.each(['a.parquet', 'a.pq'])('decodes Parquet rows from %s', async (path) => {
    const rows = await parseSampleRows(path, tenRows());
    expect(rows).toHaveLength(10);
    expect(rows[0]).toEqual({ n: 'row-0' });
    expect(rows[9]).toEqual({ n: 'row-9' });
  });

  it('returns no rows for an unknown extension', async () => {
    expect(await parseSampleRows('a.txt', new Blob(['{"a":1}']))).toEqual([]);
  });

  it('caps JSONL at 10 rows', async () => {
    const rows = await parseSampleRows('a.jsonl', new Blob([lines(15)]));
    expect(rows).toHaveLength(10);
    expect(rows[9]).toEqual({ i: 9 });
  });

  it('caps CSV at 10 rows', async () => {
    const csv = 'i\n' + Array.from({ length: 15 }, (_, i) => i).join('\n');
    expect(await parseSampleRows('a.csv', new Blob([csv]))).toHaveLength(10);
  });
});
