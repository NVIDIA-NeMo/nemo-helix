// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import {
  FilesetFileSummaryView,
  type FilesetFileSummaryViewProps,
} from '@nemo/common/src/components/FilesetPicker/FilesetFileSummaryView';
import { loadStudioFilePreview } from '@nemo/common/src/components/FilesetPicker/loadStudioFilePreview';
import { filesListFilesetFiles, filesUploadFile } from '@nemo/sdk/generated/platform/files';
import type { FC } from 'react';

export interface FilesetFileSummaryProps extends Omit<
  FilesetFileSummaryViewProps,
  'listFilesetFiles' | 'loadContent' | 'uploadFile'
> {
  /** Offers uploads in sections with `upload`. Set it only for local filesets. */
  allowUpload?: boolean;
}

export const FilesetFileSummary: FC<FilesetFileSummaryProps> = ({ allowUpload, ...props }) => (
  <FilesetFileSummaryView
    {...props}
    listFilesetFiles={filesListFilesetFiles}
    loadContent={loadStudioFilePreview}
    uploadFile={allowUpload ? filesUploadFile : undefined}
  />
);
