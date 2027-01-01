// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import type { ReactNode } from 'react';

import type { Column, Row } from '@tanstack/react-table';

import { childrenToText } from '@nvidia/foundations-react-core/lib';

/**
 * Escapes a string value for CSV format using RFC 4180 rules.
 * Values containing commas, double-quotes, or newlines are wrapped in quotes,
 * with internal double-quotes escaped by doubling them.
 */
export function escapeCSV(value: string): string {
  if (/[,"\n\r]/.test(value)) {
    return `"${value.replace(/"/g, '""')}"`;
  }
  return value;
}

/**
 * Generates a CSV string from table rows and columns.
 * Filters out prebuilt columns (selection, expansion, actions) and uses
 * childrenToText to convert ReactNode headers to strings.
 */
export function generateCSV<TData>(rows: Row<TData>[], columns: Column<TData>[]): string {
  const dataColumns = columns.filter((col) => !col.columnDef.meta?._isPrebuiltColumn);

  const headers = dataColumns.map((col) =>
    escapeCSV(childrenToText(col.columnDef.header as ReactNode))
  );

  const dataRows = rows.map((row) =>
    dataColumns.map((col) => escapeCSV(String(row.getValue(col.id) ?? '')))
  );

  return [headers, ...dataRows].map((row) => row.join(',')).join('\n');
}

/**
 * Triggers a browser download of file content.
 */
export function downloadFile(content: string, filename: string, mimeType: string): void {
  const blob = new Blob([content], { type: mimeType });
  const url = URL.createObjectURL(blob);
  const link = document.createElement('a');
  link.href = url;
  link.download = filename;
  link.click();
  URL.revokeObjectURL(url);
}
