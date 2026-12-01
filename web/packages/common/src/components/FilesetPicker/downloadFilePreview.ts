// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import type { DownloadFilesetFile } from '@nemo/common/src/api/filesets/filesetPages';
import { FILE_PREVIEW_MAX_BYTES, parseContentLength } from '@nemo/common/src/utils/filePreview';
import { customFetch } from '@nemo/sdk/generated/fetchers/platform';
import {
  filesDownloadFile,
  getFilesDownloadFileQueryKey,
} from '@nemo/sdk/generated/platform/files';
import { platformFetch } from '@nemo/sdk/src/utils/platformRequest';

/**
 * Downloads one byte past {@link FILE_PREVIEW_MAX_BYTES} so the preview can tell a capped file from
 * one that fits. The Files service rejects a range past the end of the file, hence the HEAD.
 * Parquet keeps its schema in a footer, so it downloads whole.
 */
export const downloadFilePreview: DownloadFilesetFile = async (workspace, name, path, signal) => {
  if (path.toLowerCase().endsWith('.parquet')) {
    return filesDownloadFile(workspace, name, path, signal);
  }
  const [url] = getFilesDownloadFileQueryKey(
    encodeURIComponent(workspace),
    encodeURIComponent(name),
    encodeURIComponent(path)
  );
  const head = await platformFetch(url, { method: 'HEAD', signal });
  if (!head.ok) {
    throw new Error(`Couldn't load the file (HTTP ${head.status}).`);
  }
  const size = parseContentLength(head.headers.get('content-length'));
  if (size === null || size <= FILE_PREVIEW_MAX_BYTES) {
    return filesDownloadFile(workspace, name, path, signal);
  }
  return customFetch<Blob>({
    url,
    method: 'GET',
    responseType: 'blob',
    signal,
    headers: { Range: `bytes=0-${FILE_PREVIEW_MAX_BYTES}` },
  });
};
