// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import type { DownloadFilesetFile } from '@nemo/common/src/api/filesets/filesetPages';
import {
  FilesetFilePreviewPanel,
  type FilesetFilePreviewPanelProps,
} from '@nemo/common/src/components/FilesetPicker/FilesetFilePreviewPanel';
import { loadPreviewFromDownload } from '@nemo/common/src/components/FilesetPicker/readFilePreview';
import type { FC } from 'react';

export interface FilesetFilePreviewCoreProps extends Omit<
  FilesetFilePreviewPanelProps,
  'loadContent'
> {
  downloadFile: DownloadFilesetFile;
}

export const FilesetFilePreviewCore: FC<FilesetFilePreviewCoreProps> = ({
  downloadFile,
  ...props
}) => <FilesetFilePreviewPanel {...props} loadContent={loadPreviewFromDownload(downloadFile)} />;
