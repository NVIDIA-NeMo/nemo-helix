// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

import type {
  FilesetFileOutput,
  FilesetOutput,
  FilesetPurpose,
} from '@nemo/sdk/generated/platform/schema';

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
