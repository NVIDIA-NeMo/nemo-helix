// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import {
  FilesetFilePreviewPanel,
  type FilesetFilePreviewPanelProps,
} from '@nemo/common/src/components/FilesetPicker/FilesetFilePreviewPanel';
import {
  capPreviewText,
  PARQUET_PREVIEW_MAX_ROWS,
} from '@nemo/common/src/components/FilesetPicker/readFilePreview';
import type { LoadFilePreview } from '@nemo/common/src/components/FilesetPicker/types';
import { fetchFileContent } from '@nemo/common/src/utils/fileContent';
import type { FC } from 'react';

const loadFilePreview: LoadFilePreview = async (workspace, filesetName, filePath) => {
  let range: [number, number] | undefined;
  if (filePath.toLowerCase().endsWith('.parquet')) {
    range = [0, PARQUET_PREVIEW_MAX_ROWS];
  }
  const text = await fetchFileContent({ workspace, name: filesetName, path: filePath, range });
  if (text.includes('\0')) {
    return null;
  }
  return capPreviewText(text);
};

export type FilesetFilePreviewProps = Omit<FilesetFilePreviewPanelProps, 'loadContent'>;

export const FilesetFilePreview: FC<FilesetFilePreviewProps> = (props) => (
  <FilesetFilePreviewPanel {...props} loadContent={loadFilePreview} />
);
