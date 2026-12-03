// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import type { FilePreview } from '@nemo/common/src/components/FilesetPicker/types';

export interface RowEstimate {
  count: number;
  isEstimate: boolean;
}

function countLines(text: string): number {
  return text.split(/\r?\n/).filter((line) => line.trim().length > 0).length;
}

/** Records in a whole `.json` file: an array's length, or its lines when it holds JSON lines. */
function rowsInJson(text: string): number {
  try {
    const parsed: unknown = JSON.parse(text);
    if (Array.isArray(parsed)) {
      return parsed.length;
    }
    return 1;
  } catch {
    return countLines(text);
  }
}

function rowsInText(text: string, path: string): number | undefined {
  const name = path.toLowerCase();
  if (name.endsWith('.jsonl')) {
    return countLines(text);
  }
  if (name.endsWith('.csv')) {
    return Math.max(countLines(text) - 1, 0);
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
  const bytesRead = new TextEncoder().encode(preview.text).length;
  const whole = bytesRead === 0 || bytesRead >= size;
  if (path.toLowerCase().endsWith('.json')) {
    if (!whole) {
      return undefined;
    }
    return { count: rowsInJson(preview.text), isEstimate: false };
  }
  const rows = rowsInText(preview.text, path);
  if (rows === undefined) {
    return undefined;
  }
  if (whole) {
    return { count: rows, isEstimate: false };
  }
  return { count: Math.round((rows * size) / bytesRead), isEstimate: true };
}
