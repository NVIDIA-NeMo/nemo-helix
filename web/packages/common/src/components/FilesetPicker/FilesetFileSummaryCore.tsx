// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import type { DownloadFilesetFile } from '@nemo/common/src/api/filesets/filesetPages';
import {
  FilesetFileSummaryView,
  type FilesetFileSummaryViewProps,
} from '@nemo/common/src/components/FilesetPicker/FilesetFileSummaryView';
import { loadPreviewFromDownload } from '@nemo/common/src/components/FilesetPicker/readFilePreview';
import type { FC } from 'react';

export interface FilesetFileSummaryCoreProps extends Omit<
  FilesetFileSummaryViewProps,
  'loadContent'
> {
  downloadFile: DownloadFilesetFile;
}

export const FilesetFileSummaryCore: FC<FilesetFileSummaryCoreProps> = ({
  downloadFile,
  ...props
}) => <FilesetFileSummaryView {...props} loadContent={loadPreviewFromDownload(downloadFile)} />;
