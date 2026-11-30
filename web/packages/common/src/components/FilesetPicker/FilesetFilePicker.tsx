// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import {
  FilesetFilePickerCore,
  type FilesetFilePickerCoreProps,
} from '@nemo/common/src/components/FilesetPicker/FilesetFilePickerCore';
import {
  filesListFilesetFiles,
  filesListFilesets,
  filesRetrieveFileset,
} from '@nemo/sdk/generated/platform/files';
import type { FC } from 'react';

export type FilesetFilePickerProps = Omit<
  FilesetFilePickerCoreProps,
  'listFilesets' | 'retrieveFileset' | 'listFilesetFiles'
>;

export const FilesetFilePicker: FC<FilesetFilePickerProps> = (props) => (
  <FilesetFilePickerCore
    {...props}
    listFilesets={filesListFilesets}
    retrieveFileset={filesRetrieveFileset}
    listFilesetFiles={filesListFilesetFiles}
  />
);
