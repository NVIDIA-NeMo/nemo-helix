// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { toJsonl } from '@nemo/common/src/utils/download';
import { FILE_PREVIEW_MAX_BYTES } from '@nemo/common/src/utils/fileContent';
import { readParquetObjects } from '@nemo/common/src/utils/parseRecords';

export const PARQUET_PREVIEW_MAX_ROWS = 1000;

function trimToLastLine(text: string): string {
  const lastNewline = text.lastIndexOf('\n');
  if (lastNewline < 0) {
    return text.replace(/�$/, '');
  }
  return text.slice(0, lastNewline + 1);
}

/**
 * Text to show for a downloaded file, or null when its content is binary. Text over
 * {@link FILE_PREVIEW_MAX_BYTES} is cut at its last full line; parquet shows its first
 * {@link PARQUET_PREVIEW_MAX_ROWS} rows as JSONL under the same cap.
 */
export async function readFilePreview(blob: Blob, path: string): Promise<string | null> {
  if (path.toLowerCase().endsWith('.parquet')) {
    const rows = await readParquetObjects(blob, { rowEnd: PARQUET_PREVIEW_MAX_ROWS });
    if (rows.length === 0) {
      return '';
    }
    const jsonl = `${toJsonl(rows)}\n`;
    if (jsonl.length <= FILE_PREVIEW_MAX_BYTES) {
      return jsonl;
    }
    return trimToLastLine(jsonl.slice(0, FILE_PREVIEW_MAX_BYTES));
  }
  const truncated = blob.size > FILE_PREVIEW_MAX_BYTES;
  const text = await blob.slice(0, FILE_PREVIEW_MAX_BYTES).text();
  if (text.includes('\0')) {
    return null;
  }
  if (truncated) {
    return trimToLastLine(text);
  }
  return text;
}
