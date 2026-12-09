// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

/** Synthetic column when a line is valid JSON but not a plain object (array, scalar, null). */
export const JSONL_SAMPLE_SCALAR_KEY = '__jsonlSampleScalar__';

/** Synthetic column when the line is not valid JSON; cell holds the raw line text. */
export const JSONL_SAMPLE_RAW_LINE_KEY = '__jsonlSampleRawLine__';

export interface JsonlObjectSampleRow {
  id: string;
  /** 1-based index within the sample */
  rowIndex: number;
  /** Top-level key to value for this row (values may be nested structures as JSON in cells). */
  values: Record<string, unknown>;
}

export interface JsonlObjectSampleRows {
  rows: JsonlObjectSampleRow[];
  /** Stable column key list, in first-seen key order across rows. */
  columnKeys: string[];
}

/** Plain objects pass through; any other value lands in the synthetic scalar column. */
const toSampleValues = (record: unknown): Record<string, unknown> =>
  record !== null && typeof record === 'object' && !Array.isArray(record)
    ? (record as Record<string, unknown>)
    : { [JSONL_SAMPLE_SCALAR_KEY]: JSON.stringify(record) };

const buildRows = (valuesList: Record<string, unknown>[]): JsonlObjectSampleRows => {
  const columnKeys: string[] = [];
  const keySeen = new Set<string>();

  const rows = valuesList.map((values, i) => {
    for (const k of Object.keys(values)) {
      if (!keySeen.has(k)) {
        keySeen.add(k);
        columnKeys.push(k);
      }
    }
    return { id: `jsonl-sample-${i}`, rowIndex: i + 1, values };
  });

  return { rows, columnKeys };
};

/**
 * Turns a newline-delimited sample (from {@link sampleTextLines}) into rows of objects and a
 * stable column key list (first-seen key order across rows).
 */
export function buildRowsAndKeysFromJsonlSample(text: string): JsonlObjectSampleRows {
  const lines = text.split('\n').filter((line) => line.trim().length > 0);
  return buildRows(
    lines.map((line) => {
      try {
        return toSampleValues(JSON.parse(line));
      } catch {
        return { [JSONL_SAMPLE_RAW_LINE_KEY]: line };
      }
    })
  );
}

/**
 * Turns already-parsed records (e.g. CSV rows or a JSON array) into rows and a stable column key
 * list, the same shape {@link buildRowsAndKeysFromJsonlSample} returns.
 */
export function buildRowsAndKeysFromRecords(records: readonly unknown[]): JsonlObjectSampleRows {
  return buildRows(records.map(toSampleValues));
}

export function formatJsonlSampleCellValue(value: unknown): string {
  if (value === undefined) {
    return '';
  }
  if (value === null) {
    return 'null';
  }
  if (typeof value === 'string') {
    return value;
  }
  if (typeof value === 'number' || typeof value === 'boolean') {
    return String(value);
  }
  try {
    return JSON.stringify(value);
  } catch {
    return String(value);
  }
}

export function labelForJsonlSampleColumnKey(key: string): string {
  if (key === JSONL_SAMPLE_SCALAR_KEY) {
    return '(non-object JSON)';
  }
  if (key === JSONL_SAMPLE_RAW_LINE_KEY) {
    return '(unparsed line)';
  }
  return key;
}
