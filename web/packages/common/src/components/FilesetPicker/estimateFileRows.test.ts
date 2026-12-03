// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { estimateFileRows } from '@nemo/common/src/components/FilesetPicker/estimateFileRows';

const sizeOf = (text: string) => new TextEncoder().encode(text).length;

describe('estimateFileRows', () => {
  it('counts non-blank JSONL lines exactly when the preview is the whole file', () => {
    const text = '{"a":1}\n\n{"a":2}\n';

    expect(estimateFileRows({ text }, 'train.jsonl', sizeOf(text))).toEqual({
      count: 2,
      isEstimate: false,
    });
  });

  it('leaves out the CSV header', () => {
    const text = 'q,a\nhi,hello\nbye,goodbye\n';

    expect(estimateFileRows({ text }, 'data.csv', sizeOf(text))?.count).toBe(2);
  });

  it('scales a partial preview up by the file size', () => {
    const text = '{"a":1}\n{"a":2}\n';

    expect(estimateFileRows({ text }, 'train.jsonl', sizeOf(text) * 4)).toEqual({
      count: 8,
      isEstimate: true,
    });
  });

  it('uses a row total from the file over the preview', () => {
    expect(estimateFileRows({ text: '{"a":1}\n', totalRows: 900 }, 'train.parquet', 10)).toEqual({
      count: 900,
      isEstimate: false,
    });
  });

  it('counts the records of a JSON array, not its lines', () => {
    const text = '[\n  {"a": 1},\n  {"a": 2}\n]\n';

    expect(estimateFileRows({ text }, 'train.json', sizeOf(text))).toEqual({
      count: 2,
      isEstimate: false,
    });
  });

  it('counts the lines of a .json file holding JSON lines', () => {
    const text = '{"a":1}\n{"a":2}\n{"a":3}\n';

    expect(estimateFileRows({ text }, 'train.json', sizeOf(text))?.count).toBe(3);
  });

  it('has no count for a partly read .json file', () => {
    const text = '[{"a": 1},\n';

    expect(estimateFileRows({ text }, 'train.json', sizeOf(text) * 10)).toBeUndefined();
  });

  it('has no count for formats without rows', () => {
    expect(estimateFileRows({ text: '# Notes\n' }, 'README.md', 8)).toBeUndefined();
  });
});
