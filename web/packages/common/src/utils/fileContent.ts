// SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { isBinaryExtension } from '@nemo/common/src/utils/binaryFile';
import { toJsonl } from '@nemo/common/src/utils/download';
import { logger } from '@nemo/common/src/utils/logger';
import { readParquetObjects } from '@nemo/common/src/utils/parseRecords';
import { customFetch } from '@nemo/sdk/generated/fetchers/platform';
import {
  filesDownloadFile,
  getFilesDownloadFileQueryKey,
} from '@nemo/sdk/generated/platform/files';
import { platformFetch } from '@nemo/sdk/src/utils/platformRequest';

export const FILE_PREVIEW_MAX_BYTES = 512 * 1024;

export const EDITOR_MAX_BYTES = 8 * 1024 * 1024;

export interface FetchFileContentParams {
  workspace: string;
  name: string;
  path: string;
  /** Rows for parquet, bytes (inclusive) for anything else. */
  range?: [number, number];
  /** The whole file, for editing; refuses files over {@link EDITOR_MAX_BYTES}. Ignored with `range`. */
  fullContent?: boolean;
  fileSize?: number | null;
}

export function parseContentLength(header: string | null): number | null {
  if (header === null || !/^\d+$/.test(header)) {
    return null;
  }
  const size = Number(header);
  if (!Number.isSafeInteger(size)) {
    return null;
  }
  return size;
}

export function getFilesetFilePath(workspace: string, name: string, path: string): string {
  const [fileUrl] = getFilesDownloadFileQueryKey(
    encodeURIComponent(workspace),
    encodeURIComponent(name),
    encodeURIComponent(path)
  );
  return fileUrl;
}

export async function fetchFilesetFileMetadata(fileUrl: string, signal?: AbortSignal) {
  const response = await platformFetch(fileUrl, { method: 'HEAD', signal });
  if (!response.ok) {
    throw new Error('Unable to find base file.');
  }
  return {
    size: parseContentLength(response.headers.get('content-length')),
    mimeType: response.headers.get('content-type') ?? undefined,
  };
}

/** Without `range` or `fullContent`, text over {@link FILE_PREVIEW_MAX_BYTES} is cut at its last full line. */
export async function fetchFileContent({
  workspace,
  name,
  path,
  range,
  fullContent,
  fileSize: knownFileSize,
}: FetchFileContentParams): Promise<string> {
  if (isBinaryExtension(path)) {
    throw new Error('Text preview not available for binary files.');
  }

  const fileUrl = getFilesetFilePath(workspace, name, path);
  let fileSize: number | null;
  try {
    fileSize =
      knownFileSize === undefined ? (await fetchFilesetFileMetadata(fileUrl)).size : knownFileSize;
  } catch {
    throw new Error('Unable to find base file.');
  }

  if (fullContent && range === undefined) {
    if (fileSize === null || fileSize > EDITOR_MAX_BYTES) {
      throw new Error('File is too large to edit in the browser.');
    }
  }

  if (path.toLowerCase().endsWith('.parquet')) {
    try {
      const blob = await filesDownloadFile(workspace, name, path);
      if (!blob) {
        throw new Error('Invalid response while downloading parquet file');
      }
      const rows = await readParquetObjects(blob, { rowStart: range?.[0], rowEnd: range?.[1] });
      if (rows.length === 0) {
        return '';
      }
      return `${toJsonl(rows)}\n`;
    } catch (err) {
      logger.error('Invalid response while downloading parquet file', err);
      throw new Error('Invalid response while downloading parquet file');
    }
  }

  const isSizeCappedPreview =
    !fullContent && range === undefined && fileSize !== null && fileSize > FILE_PREVIEW_MAX_BYTES;
  let rangeHeader: string | undefined;
  if (range) {
    rangeHeader = `bytes=${range[0]}-${range[1]}`;
  } else if (isSizeCappedPreview) {
    rangeHeader = `bytes=0-${FILE_PREVIEW_MAX_BYTES - 1}`;
  }
  const blob = await customFetch<Blob>({
    url: fileUrl,
    method: 'GET',
    responseType: 'blob',
    ...(rangeHeader ? { headers: { Range: rangeHeader } } : {}),
  });
  const text = await blob.text();
  if (!isSizeCappedPreview) {
    return text;
  }
  const lastNewline = text.lastIndexOf('\n');
  if (lastNewline < 0) {
    return text;
  }
  return text.slice(0, lastNewline + 1);
}
