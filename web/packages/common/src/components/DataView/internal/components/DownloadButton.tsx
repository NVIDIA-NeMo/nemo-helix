// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import type { Column, Row, Table } from '@tanstack/react-table';

import { Button, type ButtonProps } from '@nvidia/foundations-react-core';
import { Download } from '@nemo/icons/icons';

import { useInnerDataViewContext } from '../state/context';
import type { IntentionalAny } from '../types';
import { downloadFile, generateCSV } from '../utils/csv';

export interface DownloadButtonFileContent {
  content: string;
  mimeType: string;
}

export interface PrepareDownloadContext<TData> {
  table: Table<TData>;
  rows: Row<TData>[];
  columns: Column<TData>[];
}

export interface DownloadButtonProps extends Omit<ButtonProps, 'onClick'> {
  /**
   * The filename to use when downloading the file.
   * @defaultValue "data.csv"
   */
  filename?: string;
  /**
   * Function to prepare the file content for download. Receives the table, rows, and columns
   * and should return the content string and MIME type.
   *
   * @defaultValue Returns CSV content with "text/csv;charset=utf-8;" MIME type
   *
   * @example
   * ```tsx
   * // Export as JSON
   * prepareDownload={({ rows }) => ({
   *   content: JSON.stringify(rows.map(r => r.original), null, 2),
   *   mimeType: "application/json",
   * })}
   * ```
   */
  prepareDownload?: (context: PrepareDownloadContext<IntentionalAny>) => DownloadButtonFileContent;
  /**
   * Optional callback invoked after preparing download with the rows and generated content.
   * Useful for logging or analytics.
   */
  onClick?: (data: { rows: Row<IntentionalAny>[]; content: string }) => void;
}

const defaultPrepareDownload = ({
  rows,
  columns,
}: PrepareDownloadContext<IntentionalAny>): DownloadButtonFileContent => ({
  content: generateCSV(rows, columns),
  mimeType: 'text/csv;charset=utf-8;',
});

/**
 * @remarks
 * A button that downloads table data as a file. By default exports all visible
 * (filtered) rows as CSV.
 *
 * Use the `prepareDownload` prop to customize the output
 * format (JSON, XML, etc.) or which rows to include.
 *
 * Intended for use within `DataView.Toolbar`.
 *
 * @example
 * ```tsx
 * import * as DataView from "@kui-contrib/data-view";
 *
 * // Default CSV export
 * <DataView.DownloadButton filename="my-data.csv" />
 *
 * // JSON export
 * <DataView.DownloadButton
 *   filename="data.json"
 *   prepareDownload={({ rows }) => ({
 *     content: JSON.stringify(rows.map(r => r.original), null, 2),
 *     mimeType: "application/json",
 *   })}
 * />
 *
 * // Export all rows (ignore filters)
 * <DataView.DownloadButton
 *   filename="all-data.csv"
 *   prepareDownload={({ table, columns }) => ({
 *     content: generateCSV(table.getCoreRowModel().rows, columns),
 *     mimeType: "text/csv;charset=utf-8;",
 *   })}
 * />
 * ```
 */
export function DownloadButton({
  filename = 'data.csv',
  prepareDownload = defaultPrepareDownload,
  onClick,
  children = (
    <>
      <Download variant="fill" />
      <span className="hide-mobile">Download</span>
    </>
  ),
  ...props
}: DownloadButtonProps) {
  const { table } = useInnerDataViewContext();

  const handleClick = () => {
    const rows = table.getFilteredRowModel().rows;
    const columns = table.getVisibleLeafColumns();
    const { content, mimeType } = prepareDownload({ table, rows, columns });

    onClick?.({ rows, content });
    downloadFile(content, filename, mimeType);
  };

  return (
    <Button aria-label="Download data" kind="tertiary" onClick={handleClick} {...props}>
      {children}
    </Button>
  );
}
