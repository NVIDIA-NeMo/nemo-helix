// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { type FileSampleMethod, sampleIndices } from '@nemo/common/src/utils/sampleTextLines';
import Papa from 'papaparse';

/**
 * File formats whose rows can't be sampled line by line: a CSV header and quoted multi-line
 * cells span lines, and so does a pretty-printed JSON array. JSONL needs no entry — it is
 * already one record per line.
 */
export type SampleRecordFormat = 'csv' | 'json';

/**
 * Parses CSV with its header row as column names. Values stay as the file's text.
 *
 * A preview may be cut off mid-file, which can leave the last row inside an unclosed quote.
 * That row is incomplete, so it is dropped rather than shown with a truncated cell.
 */
const parseCsvRecords = (text: string): Record<string, string>[] => {
  const { data, errors } = Papa.parse<Record<string, string>>(text, {
    header: true,
    skipEmptyLines: true,
  });
  const lastRow = data.length - 1;
  const lastRowCutOff = errors.some(
    (error) => error.type === 'Quotes' && error.row !== undefined && error.row >= lastRow
  );
  return lastRowCutOff ? data.slice(0, lastRow) : data;
};

/** A JSON array is its records; any other JSON document is one record. */
const parseJsonRecords = (text: string): unknown[] | undefined => {
  try {
    const parsed: unknown = JSON.parse(text);
    return Array.isArray(parsed) ? parsed : [parsed];
  } catch {
    return undefined;
  }
};

/**
 * Parses file text into records for sampling. Returns `undefined` when the text isn't a single
 * JSON document (a `.json` file holding JSONL, or a preview cut off mid-array), so the caller can
 * fall back to sampling it line by line.
 */
export const parseSampleRecords = (
  text: string,
  format: SampleRecordFormat
): unknown[] | undefined => (format === 'csv' ? parseCsvRecords(text) : parseJsonRecords(text));

/** Picks up to `maxRows` records with `method`, keeping their original order. */
export const sampleRecords = <T>(
  records: readonly T[],
  method: FileSampleMethod,
  maxRows: number
): T[] => sampleIndices(records.length, method, maxRows).map((index) => records[index]);
