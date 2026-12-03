// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import {
  FilesetFilePreviewPanel,
  type FilesetFilePreviewPanelProps,
} from '@nemo/common/src/components/FilesetPicker/FilesetFilePreviewPanel';
import { loadStudioFilePreview } from '@nemo/common/src/components/FilesetPicker/loadStudioFilePreview';
import type { FC } from 'react';

export type FilesetFilePreviewProps = Omit<FilesetFilePreviewPanelProps, 'loadContent'>;

export const FilesetFilePreview: FC<FilesetFilePreviewProps> = (props) => (
  <FilesetFilePreviewPanel {...props} loadContent={loadStudioFilePreview} />
);
