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
  filesUploadFile,
} from '@nemo/sdk/generated/platform/files';
import type { FC } from 'react';

export interface FilesetFilePickerProps extends Omit<
  FilesetFilePickerCoreProps,
  'listFilesets' | 'retrieveFileset' | 'listFilesetFiles' | 'uploadFile'
> {
  /** Offers an upload below the File field when the picked fileset is local. */
  allowUpload?: boolean;
}

export const FilesetFilePicker: FC<FilesetFilePickerProps> = ({ allowUpload, ...props }) => (
  <FilesetFilePickerCore
    {...props}
    listFilesets={filesListFilesets}
    retrieveFileset={filesRetrieveFileset}
    listFilesetFiles={filesListFilesetFiles}
    uploadFile={allowUpload ? filesUploadFile : undefined}
  />
);
