// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import type { DownloadFilesetFile } from '@nemo/common/src/api/filesets/filesetPages';
import type { FilePreview, LoadFilePreview } from '@nemo/common/src/components/FilesetPicker/types';
import { toJsonl } from '@nemo/common/src/utils/download';
import { FILE_PREVIEW_MAX_BYTES } from '@nemo/common/src/utils/fileContent';
import { parquetRowCount, readParquetObjects } from '@nemo/common/src/utils/parseRecords';

export const PARQUET_PREVIEW_MAX_ROWS = 1000;

function trimToLastLine(text: string): string {
  const lastNewline = text.lastIndexOf('\n');
  if (lastNewline < 0) {
    return text.replace(/�$/, '');
  }
  return text.slice(0, lastNewline + 1);
}

export function capPreviewText(text: string): string {
  const bytes = new TextEncoder().encode(text);
  if (bytes.length <= FILE_PREVIEW_MAX_BYTES) {
    return text;
  }
  return trimToLastLine(new TextDecoder().decode(bytes.subarray(0, FILE_PREVIEW_MAX_BYTES)));
}

export async function readFilePreview(blob: Blob, path: string): Promise<FilePreview | null> {
  if (path.toLowerCase().endsWith('.parquet')) {
    const [rows, totalRows] = await Promise.all([
      readParquetObjects(blob, { rowEnd: PARQUET_PREVIEW_MAX_ROWS }),
      parquetRowCount(blob),
    ]);
    if (rows.length === 0) {
      return { text: '', totalRows };
    }
    return { text: capPreviewText(`${toJsonl(rows)}\n`), totalRows };
  }
  const truncated = blob.size > FILE_PREVIEW_MAX_BYTES;
  const text = await blob.slice(0, FILE_PREVIEW_MAX_BYTES).text();
  if (text.includes('\0')) {
    return null;
  }
  // Decoding can grow invalid UTF-8 up to threefold, so the cap applies after it too.
  if (truncated) {
    return { text: capPreviewText(trimToLastLine(text)) };
  }
  return { text: capPreviewText(text) };
}

export const loadPreviewFromDownload =
  (downloadFile: DownloadFilesetFile): LoadFilePreview =>
  async (workspace, filesetName, filePath, signal) =>
    readFilePreview(await downloadFile(workspace, filesetName, filePath, signal), filePath);
