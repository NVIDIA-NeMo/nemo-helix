// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

export type SampleRow = Record<string, unknown>;
export type FieldMapping = Record<string, string>; // required column -> source column

/** Longest preview text shown for a value before it is cut off with an ellipsis. */
export const PREVIEW_MAX_LENGTH = 320;

const hasColumn = (row: SampleRow, column: string): boolean =>
  Object.prototype.hasOwnProperty.call(row, column);

/** Union of the rows' keys, in the order each key is first seen. */
export const detectColumns = (rows: readonly SampleRow[]): string[] => [
  ...new Set(rows.flatMap((row) => Object.keys(row))),
];

/** True when `column` is present in some rows but missing from others. */
export const isPartialColumn = (rows: readonly SampleRow[], column: string): boolean => {
  const present = rows.filter((row) => hasColumn(row, column)).length;
  return present > 0 && present < rows.length;
};

const describeValue = (value: unknown): string => {
  if (value === null) {
    return 'null';
  }
  if (value === '') {
    return 'Empty string';
  }
  if (typeof value === 'string') {
    return value;
  }
  if (typeof value === 'bigint') {
    return value.toString();
  }
  // JSON.stringify yields undefined for undefined/functions/symbols, and throws on nested bigint.
  return (
    JSON.stringify(value, (_key, nested) =>
      typeof nested === 'bigint' ? nested.toString() : nested
    ) ?? String(value)
  );
};

/**
 * Describes `column`'s value in the first row for display, truncated to
 * {@link PREVIEW_MAX_LENGTH} characters. Only the first row is used.
 */
export const getColumnPreview = (
  rows: readonly SampleRow[],
  column: string
): { heading: string; text: string } => {
  const heading = `Row 1 \u00b7 ${column}`;
  const [row] = rows;
  if (!row) {
    return { heading, text: 'No sample row available' };
  }
  if (!hasColumn(row, column)) {
    return { heading, text: 'Column missing in this row' };
  }
  const text = describeValue(row[column]);
  return {
    heading,
    text: text.length > PREVIEW_MAX_LENGTH ? `${text.slice(0, PREVIEW_MAX_LENGTH)}\u2026` : text,
  };
};

/** Maps each required column to the identically named source column, omitting those without one. */
export const autoSelectMapping = (
  requiredColumns: readonly string[],
  columns: readonly string[]
): FieldMapping =>
  Object.fromEntries(
    requiredColumns.filter((required) => columns.includes(required)).map((c) => [c, c])
  );
