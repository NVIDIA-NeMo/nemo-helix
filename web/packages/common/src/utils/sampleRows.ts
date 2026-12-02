// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import type { SampleRow } from '@nemo/common/src/components/FilesetPicker/fieldMapping';
import { parseJsonl, readParquetObjects } from '@nemo/common/src/utils/parseRecords';
import { parseSampleRecords } from '@nemo/common/src/utils/parseSampleRecords';

/** How many rows are read from a file to detect its columns and preview values. */
export const SAMPLE_ROW_LIMIT = 10;

const toRow = (record: unknown): SampleRow =>
  typeof record === 'object' && record !== null && !Array.isArray(record)
    ? (record as SampleRow)
    : {};

const readRecords = async (path: string, content: Blob): Promise<unknown[]> => {
  const extension = path.slice(path.lastIndexOf('.') + 1).toLowerCase();
  switch (extension) {
    case 'csv':
      return parseSampleRecords(await content.text(), 'csv') ?? [];
    case 'json': {
      const text = await content.text();
      return parseSampleRecords(text, 'json') ?? parseJsonl(text, { skipInvalid: true });
    }
    case 'jsonl':
    case 'ndjson':
      return parseJsonl(await content.text(), { skipInvalid: true });
    case 'parquet':
    case 'pq':
      return readParquetObjects(content, { rowEnd: SAMPLE_ROW_LIMIT });
    default:
      return [];
  }
};

/**
 * Reads up to {@link SAMPLE_ROW_LIMIT} rows from a CSV, JSON, JSONL/NDJSON or Parquet file,
 * chosen by the extension of `path`. Unknown extensions yield no rows; records that are not
 * objects become empty rows.
 */
export const parseSampleRows = async (path: string, content: Blob): Promise<SampleRow[]> =>
  (await readRecords(path, content)).slice(0, SAMPLE_ROW_LIMIT).map(toRow);
