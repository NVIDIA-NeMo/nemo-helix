// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import type {
  FilesetFileOutput,
  FilesetOutput,
  FilesetPurpose,
} from '@nemo/sdk/generated/platform/schema';
import type { ReactNode } from 'react';

export interface FilesetPickerNoun {
  readonly one: string;
  readonly many: string;
}

export const DEFAULT_FILESET_PICKER_NOUN: FilesetPickerNoun = { one: 'fileset', many: 'filesets' };

export type FilesetPickerPurpose = FilesetPurpose | readonly FilesetPurpose[];

export type FilesetSelectionError = 'missing' | 'unavailable';

export interface FilesetFileValue {
  /** `workspace/name`, or null. */
  filesetRef: string | null;
  /** Path inside the fileset, or null. Always null while `filesetRef` is null. */
  filePath: string | null;
}

export interface FilesetFileSelection {
  fileset?: FilesetOutput;
  file?: FilesetFileOutput;
}

export interface FilePreview {
  text: string;
  totalRows?: number;
}

export type LoadFilePreview = (
  workspace: string,
  filesetName: string,
  filePath: string,
  signal: AbortSignal
) => Promise<FilePreview | null>;

export interface FilesetFileSectionUpload {
  /** Where an uploaded file goes, such as `train/${fileName}`. `assignFiles` must place it in this section. */
  destinationPath: (fileName: string) => string;
  acceptedFileExtensions?: readonly string[];
  /** Names the files in "Upload … files", such as `training`. Defaults to the section label. */
  filesLabel?: string;
  /** False hides the upload once the section has a file. */
  multiple?: boolean;
}

export interface FilesetFileSection {
  id: string;
  label: string;
  required: boolean;
  showSampleCount?: boolean;
  emptyMessage?: ReactNode;
  upload?: FilesetFileSectionUpload;
}

export type AssignFilesetFiles = (
  files: readonly FilesetFileOutput[]
) => Partial<Record<string, readonly FilesetFileOutput[]>>;
