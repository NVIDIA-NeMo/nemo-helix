// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import {
  FilesetFileSummaryView,
  type FilesetFileSummaryViewProps,
} from '@nemo/common/src/components/FilesetPicker/FilesetFileSummaryView';
import { loadStudioFilePreview } from '@nemo/common/src/components/FilesetPicker/loadStudioFilePreview';
import { filesListFilesetFiles } from '@nemo/sdk/generated/platform/files';
import type { FC } from 'react';

export type FilesetFileSummaryProps = Omit<
  FilesetFileSummaryViewProps,
  'listFilesetFiles' | 'loadContent'
>;

export const FilesetFileSummary: FC<FilesetFileSummaryProps> = (props) => (
  <FilesetFileSummaryView
    {...props}
    listFilesetFiles={filesListFilesetFiles}
    loadContent={loadStudioFilePreview}
  />
);
