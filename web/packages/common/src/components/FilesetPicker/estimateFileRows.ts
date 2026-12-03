// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import type { FilePreview } from '@nemo/common/src/components/FilesetPicker/types';

export interface RowEstimate {
  count: number;
  isEstimate: boolean;
}

function rowsInText(text: string, path: string): number | undefined {
  const lines = text.split(/\r?\n/).filter((line) => line.trim().length > 0).length;
  const name = path.toLowerCase();
  if (name.endsWith('.jsonl') || name.endsWith('.json')) {
    return lines;
  }
  if (name.endsWith('.csv')) {
    return Math.max(lines - 1, 0);
  }
  return undefined;
}

/**
 * Rows in a file from its preview. A preview shorter than the file is scaled up by the file's
 * size, assuming the rows read are typical of the rest, as fine-tuning's training estimate does.
 */
export function estimateFileRows(
  preview: FilePreview,
  path: string,
  size: number
): RowEstimate | undefined {
  if (preview.totalRows !== undefined) {
    return { count: preview.totalRows, isEstimate: false };
  }
  const rows = rowsInText(preview.text, path);
  if (rows === undefined) {
    return undefined;
  }
  const bytesRead = new TextEncoder().encode(preview.text).length;
  if (bytesRead === 0 || bytesRead >= size) {
    return { count: rows, isEstimate: false };
  }
  return { count: Math.round((rows * size) / bytesRead), isEstimate: true };
}
