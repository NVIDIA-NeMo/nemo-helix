// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

export type SampleRow = Record<string, unknown>;
export type FieldMapping = Record<string, string>; // required column -> source column

export const detectColumns = (rows: readonly SampleRow[]): string[] => {
  throw new Error('not implemented');
};

export const isPartialColumn = (rows: readonly SampleRow[], column: string): boolean => {
  throw new Error('not implemented');
};

export const getColumnPreview = (
  rows: readonly SampleRow[],
  column: string
): { heading: string; text: string } => {
  throw new Error('not implemented');
};

export const autoSelectMapping = (
  requiredColumns: readonly string[],
  columns: readonly string[]
): FieldMapping => {
  throw new Error('not implemented');
};
