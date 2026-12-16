// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import type { DownloadFilesetFile } from '@nemo/common/src/api/filesets/filesetPages';
import { FILE_PREVIEW_MAX_BYTES, parseContentLength } from '@nemo/common/src/utils/fileContent';

export interface FilePreviewDownloadAccess {
  apiBaseUrl: string;
  auth: { getAccessToken: () => string };
}

export const createFilePreviewDownload =
  ({ apiBaseUrl, auth }: FilePreviewDownloadAccess): DownloadFilesetFile =>
  async (workspace, name, path, signal) => {
    const url = `${apiBaseUrl}/apis/files/v2/workspaces/${encodeURIComponent(workspace)}/filesets/${encodeURIComponent(name)}/-/${encodeURIComponent(path)}`;
    const headers = new Headers();
    const token = auth.getAccessToken();
    if (token) {
      headers.set('Authorization', `Bearer ${token}`);
    }

    if (!path.toLowerCase().endsWith('.parquet')) {
      const head = await fetch(url, { method: 'HEAD', headers, signal });
      if (!head.ok) {
        throw new Error(`Couldn't load the file (HTTP ${head.status}).`);
      }
      const size = parseContentLength(head.headers.get('content-length'));
      if (size !== null && size > FILE_PREVIEW_MAX_BYTES) {
        headers.set('Range', `bytes=0-${FILE_PREVIEW_MAX_BYTES}`);
      }
    }

    const response = await fetch(url, { headers, signal });
    if (!response.ok) {
      throw new Error(`Couldn't load the file (HTTP ${response.status}).`);
    }
    return response.blob();
  };
