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

/** Text to show for a file, or null when its content is binary. */
export type LoadFilePreview = (
  workspace: string,
  filesetName: string,
  filePath: string,
  signal: AbortSignal
) => Promise<string | null>;

export interface FilesetFileSummaryFile {
  path: string;
  /** Rows in the file. Leave undefined when unknown: it shows as "—", never 0. */
  sampleCount?: number;
}

export interface FilesetFileSummarySection {
  label: string;
  required: boolean;
  files: readonly FilesetFileSummaryFile[];
  showSampleCount?: boolean;
}
