// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import {
  capPreviewText,
  readFilePreview,
} from '@nemo/common/src/components/FilesetPicker/readFilePreview';
import type { LoadFilePreview } from '@nemo/common/src/components/FilesetPicker/types';
import { fetchFileContent } from '@nemo/common/src/utils/fileContent';
import { filesDownloadFile } from '@nemo/sdk/generated/platform/files';

/** Text through Studio's ranged file loader; parquet whole, since its row count is in the footer. */
export const loadStudioFilePreview: LoadFilePreview = async (
  workspace,
  filesetName,
  filePath,
  signal
) => {
  if (filePath.toLowerCase().endsWith('.parquet')) {
    return readFilePreview(
      await filesDownloadFile(workspace, filesetName, filePath, signal),
      filePath
    );
  }
  const text = await fetchFileContent({ workspace, name: filesetName, path: filePath });
  if (text.includes('\0')) {
    return null;
  }
  return { text: capPreviewText(text) };
};
