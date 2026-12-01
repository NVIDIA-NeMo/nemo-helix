// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import { downloadFilePreview } from '@nemo/common/src/components/FilesetPicker/downloadFilePreview';
import {
  FilesetFilePreviewCore,
  type FilesetFilePreviewCoreProps,
} from '@nemo/common/src/components/FilesetPicker/FilesetFilePreviewCore';
import type { FC } from 'react';

export type FilesetFilePreviewProps = Omit<FilesetFilePreviewCoreProps, 'downloadFile'>;

export const FilesetFilePreview: FC<FilesetFilePreviewProps> = (props) => (
  <FilesetFilePreviewCore {...props} downloadFile={downloadFilePreview} />
);
